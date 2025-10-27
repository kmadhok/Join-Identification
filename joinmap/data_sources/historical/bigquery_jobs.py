
"""
BigQuery historical query analyzer for join discovery.

This module extracts join patterns from BigQuery job history to build
a baseline understanding of table relationships used in practice.
"""

import logging
import pandas as pd
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from pathlib import Path
import json
from .llm_sql_parser import LLMSQLParser

logger = logging.getLogger(__name__)


class BigQueryJobAnalyzer:
    """
    Analyzes BigQuery job history to extract join relationships.
    
    This processes:
    - INFORMATION_SCHEMA.JOBS_BY_* tables
    - Query text from completed jobs
    - Job statistics and patterns
    """
    
    def __init__(self, adapter, config: Dict):
        """
        Initialize BigQuery job analyzer.
        
        Args:
            adapter: Database adapter for executing queries
            config: Configuration dictionary with BigQuery settings
        """
        self.adapter = adapter
        self.config = config
        
        # Configuration for historical analysis
        self.lookback_days = config.get('historical', {}).get('lookback_days', 30)
        self.min_query_age_days = config.get('historical', {}).get('min_query_age_days', 1)
        self.max_queries_to_analyze = config.get('historical', {}).get('max_queries_to_analyze', 10000)
        
        # CSV file configuration - check hybrid section first, then regular historical
        self.csv_file_path = (config.get('hybrid', {}).get('historical', {}).get('sources', {}).get('csv_file') or
                              config.get('historical', {}).get('sources', {}).get('csv_file'))
        self.use_csv = self.csv_file_path is not None and Path(self.csv_file_path).exists()

        
        # LLM parsing configuration - check hybrid section first, then regular historical
        llm_config = (config.get('hybrid', {}).get('historical', {}).get('llm', {}) or
                     config.get('historical', {}).get('llm', {}))
        self.use_llm = llm_config.get('enabled', False)
        self.llm_parser = None
        
        if self.use_llm:
            llm_config = (config.get('hybrid', {}).get('historical', {}).get('llm', {}) or
                         config.get('historical', {}).get('llm', {}))
            self.llm_parser = LLMSQLParser(llm_config)
        
    def extract_join_patterns(self) -> pd.DataFrame:
        """
        Extract join patterns from historical queries (BigQuery or CSV).
        
        Returns:
            DataFrame with join patterns including:
            - table1, table2: joined tables
            - column1, column2: join columns
            - join_type: INNER, LEFT, RIGHT, FULL
            - query_count: number of times this join was seen
            - last_seen: most recent timestamp
            - confidence_score: weighted score (0-1)
        """
        if self.use_llm:
            source_type = "LLM-enhanced parsing"
        elif self.use_csv:
            source_type = "CSV file"
        else:
            source_type = "BigQuery job history"
            
        logger.info(f"Extracting join patterns from {source_type}...")
        
        try:
            # Step 1: Get recent queries from source
            if self.use_csv:
                query_df = self._get_queries_from_csv()
            else:
                query_df = self._get_recent_queries()
            
            logger.info(f"Found {len(query_df)} queries from {source_type}")
            
            if query_df.empty:
                logger.warning(f"No queries found in {source_type}")
                return pd.DataFrame()
            
            # Step 2: Parse joins using appropriate method
            if self.use_llm and self.llm_parser:
                parse_df = self._parse_joins_with_llm(query_df)
            else:
                parse_df = self._parse_joins_from_queries(query_df)
                
            logger.info(f"Extracted {len(parse_df)} join relationships from queries")
            
            # Step 3: Aggregate and score patterns
            aggregated_df = self._aggregate_join_patterns(parse_df)
            logger.info(f"Aggregated to {len(aggregated_df)} unique join patterns")
            
            return aggregated_df
            
        except Exception as e:
            logger.error(f"Error extracting join patterns: {e}", exc_info=True)
            return pd.DataFrame()
    
    def _get_recent_queries(self) -> pd.DataFrame:
        """Get recent queries from BigQuery job history."""
        project = self.config['connection']['project']
        
        sql = f"""
        SELECT 
            job_id,
            user_email,
            creation_time,
            start_time,
            end_time,
            query,
            state,
            error_result,
            total_bytes_processed,
            total_slot_ms,
            destination_table,
            statement_type
        FROM `{project}`.`region-us`.INFORMATION_SCHEMA.JOBS_BY_USER
        WHERE 
            creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {self.lookback_days} DAY)
            AND creation_time <= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {self.min_query_age_days} DAY)
            AND statement_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'MERGE')
            AND state = 'DONE'
            AND error_result IS NULL
            AND query IS NOT NULL
            -- Exclude system queries
            AND user_email NOT LIKE '%@google.com'
        ORDER BY creation_time DESC
        LIMIT {self.max_queries_to_analyze}
        """
        
        try:
            with self.adapter:
                result_df = self.adapter.query(sql)
                
            if hasattr(result_df, 'to_pandas'):
                df = result_df.to_pandas()
            else:
                df = pd.DataFrame(result_df)
            
            return df
            
        except Exception as e:
            logger.error(f"Error querying BigQuery job history: {e}")
            return pd.DataFrame()
    
    def _get_queries_from_csv(self) -> pd.DataFrame:
        """Load queries from CSV file."""
        try:
            df = pd.read_csv(self.csv_file_path)
            logger.info(f"Loaded {len(df)} queries from CSV file: {self.csv_file_path}")
            
            # Normalize CSV to expected format
            df = self._normalize_csv_format(df)
            
            # Filter by lookback days if timestamp available
            timestamp_col = self._find_timestamp_column(df)
            if timestamp_col and timestamp_col in df.columns:
                df[timestamp_col] = pd.to_datetime(df[timestamp_col], errors='coerce')
                cutoff_date = datetime.now() - timedelta(days=self.lookback_days)
                try:
                    df = df[df[timestamp_col] >= cutoff_date]
                except Exception as filter_error:
                    logger.warning(f"Could not filter by date: {filter_error}")
                logger.info(f"Filtered to {len(df)} queries within {self.lookback_days} days")
            
            # Limit to max_queries if needed
            if len(df) > self.max_queries_to_analyze:
                # Sort by timestamp if available, otherwise just take first N
                if timestamp_col and timestamp_col in df.columns:
                    try:
                        df = df.sort_values(timestamp_col, ascending=False)
                    except Exception as sort_error:
                        logger.warning(f"Could not sort by timestamp: {sort_error}")
                df = df.head(self.max_queries_to_analyze)
                logger.info(f"Limited to {len(df)} queries (max_queries_to_analyze)")
            
            return df
            
        except Exception as e:
            logger.error(f"Error loading queries from CSV: {e}", exc_info=True)
            return pd.DataFrame()
    
    def _normalize_csv_format(self, df: pd.DataFrame) -> pd.DataFrame:
        """Normalize CSV to expected format with standard column names."""
        # Handle case-insensitive column names
        df.columns = [col.lower().strip() for col in df.columns]
        
        # Map common column names to standard names
        column_mapping = {
            'sql': 'query_text',
            'query': 'query_text', 
            'query_sql': 'query_text',
            'statement': 'query_text',
            'statement_text': 'query_text',
            'created_at': 'timestamp',
            'executed_at': 'timestamp',
            'run_at': 'timestamp',
            'date': 'timestamp',
            'datetime': 'timestamp',
            'time': 'timestamp',
            'user': 'user_email',
            'username': 'user_email',
            'email': 'user_email'
        }
        
        for old_name, new_name in column_mapping.items():
            if old_name in df.columns and new_name not in df.columns:
                df = df.rename(columns={old_name: new_name})
        
        # Generate fake job_id if not present
        if 'job_id' not in df.columns:
            df['job_id'] = [f'csv_job_{i:06d}' for i in range(len(df))]
        
        # Generate missing required columns with defaults
        if 'state' not in df.columns:
            df['state'] = 'DONE'
        if 'statement_type' not in df.columns:
            df['statement_type'] = 'SELECT'
        if 'user_email' not in df.columns:
            df['user_email'] = 'csv_user'
        
        return df
    
    def _find_timestamp_column(self, df: pd.DataFrame) -> Optional[str]:
        """Find the timestamp column in the DataFrame."""
        # Look for common timestamp column names
        timestamp_candidates = [
            'timestamp', 'created_at', 'executed_at', 'run_at', 'date', 'datetime',
            'time', 'query_time', 'start_time', 'end_time', 'creation_time'
        ]
        
        for col in timestamp_candidates:
            if col in df.columns:
                return col
        
        return None
    
    def _get_query_column(self, df: pd.DataFrame) -> Optional[str]:
        """Find the query text column in the DataFrame."""
        # Look for common query column names
        query_candidates = [
            'query_text', 'query', 'sql', 'statement', 'statement_text', 'query_sql'
        ]
        
        for col in query_candidates:
            if col in df.columns:
                return col
        
        return None
    
    def _extract_table_names_from_sql(self, query: str) -> List[str]:
        """Extract table names from SQL query (simple version)."""
        import re
        
        tables = []
        try:
            # Simple pattern to extract table names after FROM and JOIN
            from_pattern = r'FROM\s+([`\w\.]+)'
            join_pattern = r'JOIN\s+([`\w\.]+)'
            
            from_matches = re.findall(from_pattern, query, re.IGNORECASE)
            join_matches = re.findall(join_pattern, query, re.IGNORECASE)
            
            for match in from_matches + join_matches:
                # Extract just table name (remove project.dataset. prefix if present)
                table_name = match.split('.')[-1].strip('`')
                if table_name and table_name not in tables:
                    tables.append(table_name)
                    
        except Exception:
            pass  # Return empty list on error
            
        return tables
    
    def _parse_joins_with_llm(self, query_df: pd.DataFrame) -> pd.DataFrame:
        """Parse joins using LLM for complex SQL analysis."""
        joins = []
        
        logger.info(f"Using LLM to parse {len(query_df)} queries")
        
        try:
            # Extract queries from DataFrame
            sql_queries = []
            for _, row in query_df.iterrows():
                job_id = row.get('job_id', row.get('job_id', f'llm_job_{len(sql_queries)}'))
                creation_time = row.get('creation_time', row.get('timestamp', datetime.now()))
                query_text = row.get('query', row.get('query_text', ''))
                
                if query_text.strip():
                    sql_queries.append({
                        'job_id': job_id,
                        'creation_time': creation_time,
                        'sql': query_text.strip()
                    })
            
            # Process queries in batches
            batch_size = self.llm_parser.config.get('batch_size', 5)
            all_joins = []
            
            for i in range(0, len(sql_queries), batch_size):
                batch = sql_queries[i:i + batch_size]
                batch_sql = [q['sql'] for q in batch]
                
                logger.debug(f"Processing batch {i//batch_size + 1}/{(len(sql_queries) + batch_size - 1)//batch_size}")
                
                # Use LLM to extract joins
                batch_joins = self.llm_parser.batch_extract_joins(batch_sql)
                
                # Add query metadata
                for j, join in enumerate(batch_joins):
                    original_query_idx = join.get('query_index', 0) + i
                    if original_query_idx < len(sql_queries):
                        original_query = sql_queries[original_query_idx]
                        join.update({
                            'job_id': original_query['job_id'],
                            'creation_time': original_query['creation_time'],
                            'table1': join.get('table1'),
                            'table2': join.get('table2'),
                            'column1': join.get('column1'),
                            'column2': join.get('column2'),
                            'join_type': join.get('join_type', 'INNER'),
                            'query_fragment': join.get('sql_fragment', ''),
                            'confidence_score': join.get('confidence', 0.5),
                            'validated': join.get('validated', False),
                            'llm_extracted': True
                        })
                        
                all_joins.extend(batch_joins)
            
            logger.info(f"LLM extracted {len(all_joins)} total joins from {len(sql_queries)} queries")
            return pd.DataFrame(all_joins)
            
        except Exception as e:
            logger.error(f"Error in LLM join parsing: {e}", exc_info=True)
            # Fall back to traditional parsing
            logger.info("Falling back to traditional regex parsing")
            return self._parse_joins_from_queries(query_df)
    
    def _parse_joins_from_queries(self, query_df: pd.DataFrame) -> pd.DataFrame:
        """Parse individual join relationships from query text."""
        joins = []
        
        for _, row in query_df.iterrows():
            # Get query text from either BigQuery format or CSV format
            query_text = row.get('query', row.get('query_text', ''))
            job_id = row.get('job_id', 'unknown')
            creation_time = row.get('creation_time', row.get('timestamp', datetime.now()))
            
            try:
                query_joins = self._extract_joins_from_sql(query_text)
                
                for join in query_joins:
                    joins.append({
                        'job_id': job_id,
                        'creation_time': creation_time,
                        'table1': join['table1'],
                        'table2': join['table2'],
                        'column1': join['column1'],
                        'column2': join['column2'],
                        'join_type': join['join_type'],
                        'query_fragment': join.get('fragment', '')
                    })
                    
            except Exception as e:
                logger.debug(f"Could not parse joins from query {job_id}: {e}")
                continue
        
        return pd.DataFrame(joins)
    
    def _extract_joins_from_sql(self, query: str) -> List[Dict]:
        """Extract join information from SQL query text."""
        import re
        
        joins = []
        query_lower = query.lower()
        
        # Pattern 1: Explicit JOIN clauses
        join_pattern = r'(?:join|inner join|left join|right join|full join|cross join)\s+([`\w\.]+)\s+(?:as\s+([`\w]+))?\s+on\s+([^\n;]+)'
        join_matches = re.findall(join_pattern, query_lower, re.IGNORECASE)
        
        for match in join_matches:
            table_part, alias, on_clause = match
            
            # Parse ON clause for column references
            column_pattern = r'([`\w\.]+)\.([`\w]+)\s*=\s*([`\w\.]+)\.([`\w]+)'
            column_matches = re.findall(column_pattern, on_clause)
            
            for col_match in column_matches:
                table1_with_project, col1, table2_with_project, col2 = col_match
                
                # Extract just table names (remove project and schema)
                table1 = table1_with_project.split('.')[-1]
                table2 = table2_with_project.split('.')[-1]
                
                # Determine join type
                full_match = next((m for m in re.finditer(join_pattern, query_lower, re.IGNORECASE)), None)
                join_type = full_match.group(0) if full_match else 'JOIN'
                join_type = join_type.split()[0].upper()
                
                joins.append({
                    'table1': table1,
                    'table2': table2,
                    'column1': col1,
                    'column2': col2,
                    'join_type': join_type,
                    'fragment': f"{table1}.{col1} = {table2}.{col2}"
                })
        
        return joins
    
    def _aggregate_join_patterns(self, parse_df: pd.DataFrame) -> pd.DataFrame:
        """Aggregate join patterns and compute confidence scores."""
        if parse_df.empty:
            return pd.DataFrame()
        
        # Group by table pairs and columns
        grouped = parse_df.groupby(['table1', 'table2', 'column1', 'column2']).agg({
            'job_id': 'count',
            'creation_time': ['max', 'min'],
            'join_type': lambda x: x.mode().iloc[0] if not x.mode().empty else 'UNKNOWN'
        }).reset_index()
        
        # Flatten column names
        grouped.columns = ['table1', 'table2', 'column1', 'column2', 'query_count', 
                           'last_seen', 'first_seen', 'join_type']
        
        # Calculate recency score (0-1, newer = higher)
        import pandas as pd
        # Ensure both are timezone-aware for subtraction
        now = pd.Timestamp.now(tz='UTC')
        grouped['days_since_last_seen'] = (now - grouped['last_seen']).dt.days
        grouped['recency_score'] = 1 - (grouped['days_since_last_seen'] / self.lookback_days)
        grouped['recency_score'] = grouped['recency_score'].clip(0, 1)
        
        # Calculate frequency score (normalized)
        max_count = grouped['query_count'].max()
        grouped['frequency_score'] = grouped['query_count'] / max_count if max_count > 0 else 0
        
        # Combined confidence score
        grouped['confidence_score'] = (
            0.6 * grouped['frequency_score'] +
            0.4 * grouped['recency_score']
        )
        
        # Sort by confidence
        grouped = grouped.sort_values('confidence_score', ascending=False)
        
        return grouped
    
    def is_available(self) -> bool:
        """Check if historical query data is available (BigQuery or CSV)."""
        # Check CSV file first
        if self.use_csv:
            try:
                df = pd.read_csv(self.csv_file_path)
                available = len(df) > 0
                logger.info(f"CSV file found with {len(df)} queries")
                return available
            except Exception as e:
                logger.error(f"Error reading CSV file {self.csv_file_path}: {e}")
                return False
        
        # Fall back to BigQuery job history
        try:
            project = self.config['connection']['project']
            sql = f"""
            SELECT COUNT(*) as job_count
            FROM `{project}`.`region-us`.INFORMATION_SCHEMA.JOBS_BY_USER`
            WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
            AND statement_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'MERGE')
            """
            
            with self.adapter:
                result = self.adapter.query(sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                job_count = df['job_count'].iloc[0]
            else:
                job_count = result[0]['job_count']
            
            logger.info(f"BigQuery job history available: {job_count} queries")
            return job_count > 0
            
        except Exception as e:
            logger.debug(f"BigQuery job history not available: {e}")
            return False
    
    def get_metadata(self) -> Dict:
        """Get metadata about historical data availability."""
        if self.use_csv:
            return self._get_csv_metadata()
        else:
            return self._get_bigquery_metadata()
    
    def _get_csv_metadata(self) -> Dict:
        """Get metadata from CSV file."""
        metadata = {
            'source_type': 'csv_file',
            'available': False,
            'lookback_days': self.lookback_days,  # Note: doesn't apply to CSV
            'last_query_date': None,
            'total_queries': 0,
            'unique_tables': 0,
            'csv_file': self.csv_file_path
        }
        
        try:
            df = pd.read_csv(self.csv_file_path)
            
            if len(df) > 0:
                # Try to extract timestamp info
                timestamp_col = self._find_timestamp_column(df)
                if timestamp_col and timestamp_col in df.columns:
                    df[timestamp_col] = pd.to_datetime(df[timestamp_col], errors='coerce')
                    last_query_date = df[timestamp_col].max()
                else:
                    last_query_date = datetime.now()  # Default to now
                
                # Count unique tables from query text
                unique_tables = set()
                query_col = self._get_query_column(df)
                if query_col:
                    for query in df[query_col].dropna():
                        tables = self._extract_table_names_from_sql(str(query))
                        unique_tables.update(tables)
                
                metadata.update({
                    'available': True,
                    'total_queries': len(df),
                    'last_query_date': last_query_date,
                    'unique_tables': len(unique_tables)
                })
                
            logger.info(f"CSV metadata: {len(df)} queries, {len(unique_tables)} unique tables")
            
        except Exception as e:
            logger.error(f"Error reading CSV metadata: {e}")
            
        return metadata
    
    def _get_bigquery_metadata(self) -> Dict:
        """Get metadata from BigQuery job history."""
        metadata = {
            'source_type': 'bigquery_jobs',
            'available': False,
            'lookback_days': self.lookback_days,
            'last_query_date': None,
            'total_queries': 0,
            'unique_tables': 0
        }
        
        try:
            project = self.config['connection']['project']
            sql = f"""
            SELECT 
                COUNT(*) as total_queries,
                MAX(creation_time) as last_query_date
            FROM `{project}`.`region-us`.INFORMATION_SCHEMA.JOBS_BY_USER`
            WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {self.lookback_days} DAY)
            AND statement_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'MERGE')
            """
            
            with self.adapter:
                result = self.adapter.query(sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                if not df.empty:
                    metadata.update({
                        'available': True,
                        'total_queries': int(df['total_queries'].iloc[0]),
                        'last_query_date': df['last_query_date'].iloc[0]
                    })
            
        except Exception as e:
            logger.debug(f"Error getting BigQuery metadata: {e}")
            
        return metadata
