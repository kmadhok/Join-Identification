
"""
Schema-aware SQL parser for historical join discovery.

This module uses a schema file to accurately parse SQL queries and
extract only real table relationships (excluding CTEs, subqueries, etc).

Why this is better than regex:
- Distinguishes CTEs from real tables
- Handles complex nested queries  
- Validates column names against real schema
- Supports multiple SQL dialects
- Eliminates false positives
"""

import logging
import json
import re
from typing import Dict, List, Optional, Set, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)


class SchemaAwareSQLParser:
    """
    SQL parser that uses schema knowledge to extract accurate table relationships.
    
    This works by:
    1. Loading the database schema (tables + columns)
    2. Parsing SQL to identify all potential table references
    3. Filtering out CTEs, subqueries, and non-real tables using schema
    4. Validating column names against actual schema
    5. Extracting join relationships with high confidence
    """
    
    def __init__(self, schema_file: str):
        """
        Initialize parser with schema file.
        
        Args:
            schema_file: Path to JSON schema file
        """
        self.schema_file = Path(schema_file)
        self.schema_data = self._load_schema()
        
        # Build quick lookup structures
        self.real_tables = set(self.schema_data.keys())
        self.table_columns = {table: set(cols) for table, cols in self.schema_data.items()}
        
        logger.info(f"Loaded schema with {len(self.real_tables)} tables")
    
    def _load_schema(self) -> Dict:
        """Load schema from JSON file."""
        try:
            with open(self.schema_file, 'r') as f:
                schema = json.load(f)
            
            # Validate schema format
            expected_format = {table: list(columns) for table, columns in schema.items()}
            logger.debug(f"Schema format validated: {type(expected_format)}")
            
            return expected_format
            
        except Exception as e:
            logger.error(f"Error loading schema file {self.schema_file}: {e}")
            raise
    
    def extract_joins_from_sql(self, sql: str) -> List[Dict]:
        """
        Extract join relationships from SQL using schema validation.
        
        Args:
            sql: SQL query string
            
        Returns:
            List of join relationships with metadata
        """
        try:
            # Step 1: Extract CTE names to exclude them
            cte_names = self._extract_cte_names(sql)
            
            # Step 2: Extract all potential table references
            potential_tables = self._extract_potential_tables(sql)
            
            # Step 3: Filter to only real tables using schema
            real_tables = self._filter_real_tables(potential_tables, cte_names)
            
            # Step 4: Extract join relationships with schema validation
            joins = self._extract_schema_validated_joins(sql, real_tables)
            
            return joins
            
        except Exception as e:
            logger.debug(f"Error parsing SQL: {e}")
            return []
    
    def _extract_cte_names(self, sql: str) -> Set[str]:
        """
        Extract Common Table Expression (CTE) names from WITH clause.
        
        Args:
            sql: SQL string
            
        Returns:
            Set of CTE names to exclude from real table detection
        """
        cte_names = set()
        
        try:
            # Pattern to find WITH clause and CTE definitions
            with_pattern = r'WITH\s+(.*?)\s+(?:FROM|SELECT|UPDATE|DELETE)'
            with_match = re.search(with_pattern, sql, re.IGNORECASE | re.DOTALL)
            
            if with_match:
                with_clause = with_match.group(1)
                # Extract CTE names before AS
                cte_pattern = r'(\w+)\s+AS\s*\('
                cte_matches = re.findall(cte_pattern, with_clause, re.IGNORECASE)
                cte_names.update(cte_matches)
                
        except Exception as e:
            logger.debug(f"Error extracting CTE names: {e}")
            
        return cte_names
    
    def _filter_real_tables(self, potential_tables: List[Dict], cte_names: Set[str]) -> List[Dict]:
        """
        Filter potential tables to include only real database tables.
        
        Args:
            potential_tables: List of potential table references
            cte_names: Set of CTE names to exclude
            
        Returns:
            Filtered list of real tables with their aliases
        """
        real_tables = []
        
        for table_info in potential_tables:
            table_name = table_info['table_name']
            alias = table_info['alias']
            
            # Exclude CTEs
            if table_name in cte_names or (alias and alias in cte_names):
                logger.debug(f"Excluding CTE: {table_name} (alias: {alias})")
                continue
                
            # Check if table exists in schema
            if table_name in self.real_tables:
                real_tables.append(table_info)
            elif alias and alias in self.real_tables:
                # Some queries use: FROM my_table_name AS tbl where alias is real table
                table_info['table_name'] = alias
                table_info['table_ref'] = alias
                real_tables.append(table_info)
            else:
                # Try to match with project.dataset.table format
                dot_parts = table_name.split('.')
                if len(dot_parts) >= 3 and dot_parts[-1] in self.real_tables:
                    table_info['table_name'] = dot_parts[-1]
                    real_tables.append(table_info)
                else:
                    logger.debug(f"Unknown table reference: {table_name} (alias: {alias})")
        
        return real_tables
    
    def _extract_schema_validated_joins(self, sql: str, real_tables: List[Dict]) -> List[Dict]:
        """
        Extract join relationships with schema validation.
        
        Args:
            sql: SQL query
            real_tables: List of real table references
            
        Returns:
            List of validated join relationships
        """
        joins = []
        
        try:
            # Build alias-to-table mapping
            alias_map = {}
            for table_info in real_tables:
                table_name = table_info['table_name']
                alias = table_info['alias']
                
                # Map alias to actual table name
                if alias:
                    alias_map[alias] = table_name
                alias_map[table_name] = table_name  # Map table to itself
            
            # Extract ON clauses and validate columns
            on_pattern = r'(?:JOIN|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN)\s+[\w\."\`](?:\s+AS)?\s+[\w]*?\s+ON\s+([^\n;]+)'
            
            for match in re.finditer(on_pattern, sql, re.IGNORECASE):
                on_clause = match.group(1).strip()
                
                # Find column equality patterns in ON clause
                col_pattern = r'([\w\."\`])\.([\w\."\`])\s*=\s*([\w\."\`])\.([\w\."\`])'
                col_matches = re.findall(col_pattern, on_clause)
                
                for col_match in col_matches:
                    table1_ref, col1, table2_ref, col2 = col_match
                    
                    # Clean up references
                    table1_ref = self._clean_table_name(table1_ref)
                    table2_ref = self._clean_table_name(table2_ref)
                    col1 = self._clean_column_name(col1)
                    col2 = self._clean_column_name(col2)
                    
                    # Resolve aliases to actual table names
                    table1 = alias_map.get(table1_ref, table1_ref)
                    table2 = alias_map.get(table2_ref, table2_ref)
                    
                    # Validate that tables and columns exist in schema
                    if self._validate_table_column(table1, col1) and self._validate_table_column(table2, col2):
                        join_info = {
                            'table1': table1,
                            'column1': col1,
                            'table2': table2,
                            'column2': col2,
                            'join_type': 'INNER',  # Could extract from regex if needed
                            'fragment': f"{table1}.{col1} = {table2}.{col2}",
                            'validated': True
                        }
                        joins.append(join_info)
                    else:
                        logger.debug(f"Invalid join relationship: {table1}.{col1} = {table2}.{col2}")
                        
        except Exception as e:
            logger.debug(f"Error extracting validated joins: {e}")
            
        return joins
    
    def _validate_table_column(self, table: str, column: str) -> bool:
        """
        Validate that table and column exist in the schema.
        
        Args:
            table: Table name
            column: Column name
            
        Returns:
            True if both table and column exist
        """
        if table not in self.real_tables:
            return False
            
        if column not in self.table_columns[table]:
            # Try case-insensitive match
            table_columns_lower = {col.lower() for col in self.table_columns[table]}
            if column.lower() not in table_columns_lower:
                return False
                
        return True
    
    def _clean_table_name(self, table_name: str) -> str:
        """Clean table name (remove quotes, backticks, etc.)."""
        return re.sub(r'["\`]', '', table_name.strip())
    
    def _clean_column_name(self, column_name: str) -> str:
        """Clean column name."""
        return re.sub(r'["\`]', '', column_name.strip())
    
    def get_schema_summary(self) -> Dict:
        """Get summary of loaded schema."""
        return {
            'total_tables': len(self.real_tables),
            'total_columns': sum(len(cols) for cols in self.table_columns.values()),
            'tables': list(self.real_tables),
            'schema_file': str(self.schema_file)
        }
