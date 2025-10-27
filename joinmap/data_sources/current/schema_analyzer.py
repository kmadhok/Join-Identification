
"""
Current schema analyzer for join discovery.

This module provides utilities for analyzing the current database schema
to support the hybrid join discovery pipeline.
"""

import logging
from datetime import datetime
from typing import Dict, List, Optional
import pandas as pd

logger = logging.getLogger(__name__)


class CurrentSchemaAnalyzer:
    """
    Analyzes current database schema for hybrid join discovery.
    
    This provides:
    - Table metadata and statistics
    - Schema change detection
    - Table relationship analysis
    """
    
    def __init__(self, adapter, config: Dict):
        """
        Initialize schema analyzer.
        
        Args:
            adapter: Database adapter
            config: Configuration dictionary
        """
        self.adapter = adapter
        self.config = config
        
    def get_schema_metadata(self) -> Dict:
        """
        Get comprehensive metadata about current schema.
        
        Returns:
            Dictionary with schema information
        """
        metadata = {
            'tables_count': 0,
            'columns_count': 0,
            'available': False,
            'schema_last_modified': None,
            'total_size_mb': 0
        }
        
        try:
            project = self.config['connection']['project']
            dataset = self.config['connection']['dataset']
            
            # Get table count and basic information
            sql = f"""
            SELECT 
                COUNT(*) as tables_count,
                SUM(IFNULL(table_size_bytes, 0)) / (1024*1024) as total_size_mb,
                MAX(IFNULL(creation_time, CURRENT_TIMESTAMP())) as latest_creation
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES`
            WHERE table_type = 'BASE TABLE'
            """
            
            with self.adapter:
                result = self.adapter.query(sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                if not df.empty:
                    metadata.update({
                        'tables_count': int(df['tables_count'].iloc[0]),
                        'total_size_mb': float(df['total_size_mb'].iloc[0]),
                        'schema_last_modified': df['latest_creation'].iloc[0],
                        'available': True
                    })
            
            # Get column count
            columns_sql = f"""
            SELECT COUNT(*) as columns_count
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.COLUMNS`
            WHERE table_schema = '{dataset}'
            """
            
            with self.adapter:
                columns_result = self.adapter.query(columns_sql)
                
            if hasattr(columns_result, 'to_pandas'):
                columns_df = columns_result.to_pandas()
                if not columns_df.empty:
                    metadata['columns_count'] = int(columns_df['columns_count'].iloc[0])
            
            logger.info(f"Schema metadata: {metadata['tables_count']} tables, {metadata['columns_count']} columns")
            
        except Exception as e:
            logger.error(f"Error getting schema metadata: {e}")
            
        return metadata
    
    def get_table_list(self) -> List[str]:
        """Get list of all tables in current schema."""
        tables = []
        
        try:
            project = self.config['connection']['project']
            dataset = self.config['connection']['dataset']
            
            sql = f"""
            SELECT table_name
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES`
            WHERE table_type = 'BASE TABLE'
            ORDER BY table_name
            """
            
            with self.adapter:
                result = self.adapter.query(sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                tables = df['table_name'].tolist()
            else:
                tables = [row['table_name'] for row in result]
                
        except Exception as e:
            logger.error(f"Error getting table list: {e}")
            
        return tables
    
    def detect_schema_changes(self, days_back: int = 7) -> Dict:
        """
        Detect recent schema changes.
        
        Args:
            days_back: Number of days to look back for changes
            
        Returns:
            Dictionary with schema change information
        """
        changes = {
            'has_changes': False,
            'tables_created': [],
            'tables_modified': [],
            'total_changes': 0
        }
        
        try:
            project = self.config['connection']['project']
            dataset = self.config['connection']['dataset']
            
            # In BigQuery, we can check for recent table creation/modification
            sql = f"""
            SELECT 
                table_name,
                creation_time,
                last_modified_time,
                CASE 
                    WHEN creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY) 
                    THEN 'CREATED'
                    WHEN last_modified_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY) 
                    AND creation_time < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY)
                    THEN 'MODIFIED'
                    ELSE 'UNCHANGED'
                END as change_type
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES`
            WHERE table_type = 'BASE TABLE'
            AND (
                creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY)
                OR last_modified_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY)
            )
            ORDER BY creation_time DESC, last_modified_time DESC
            """
            
            with self.adapter:
                result = self.adapter.query(sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                if not df.empty:
                    changes['has_changes'] = True
                    changes['tables_created'] = df[df['change_type'] == 'CREATED']['table_name'].tolist()
                    changes['tables_modified'] = df[df['change_type'] == 'MODIFIED']['table_name'].tolist()
                    changes['total_changes'] = len(df)
                    
                    logger.info(f"Detected {changes['total_changes']} recent schema changes")
                    
        except Exception as e:
            logger.error(f"Error detecting schema changes: {e}")
            
        return changes
    
    def analyze_foreign_keys(self) -> List[Dict]:
        """
        Analyze foreign key relationships if available.
        
        Note: BigQuery doesn't enforce foreign keys, but other databases might.
        
        Returns:
            List of foreign key relationships
        """
        foreign_keys = []
        
        try:
            project = self.config['connection']['project']
            dataset = self.config['connection']['dataset']
            
            fk_sql = f"""
            SELECT 
                table_name,
                column_name,
                foreign_table_name,
                foreign_column_name
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.CONSTRAINT_TABLE_USAGE`
            WHERE constraint_type = 'FOREIGN KEY'
            """
            
            with self.adapter:
                result = self.adapter.query(fk_sql)
                
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                if not df.empty:
                    foreign_keys = df.to_dict('records')
                    logger.info(f"Found {len(foreign_keys)} foreign key constraints")
                    
        except Exception as e:
            # This is expected in BigQuery (no FK constraints)
            logger.debug(f"No foreign key information available: {e}")
            
        return foreign_keys
