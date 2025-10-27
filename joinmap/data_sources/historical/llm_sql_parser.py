
"""
LLM-enhanced SQL parser for complex historical query analysis.

Uses Gemini 2.0 Flash for sophisticated SQL parsing including:
- CTE column lineage tracing
- Complex nested queries
- Full table name resolution
- Schema validation
- Join relationship extraction
"""

import logging
import json
from typing import Dict, List, Optional, Any
from pathlib import Path
import google.generativeai as genai

logger = logging.getLogger(__name__)


class LLMSQLParser:
    """LLM-powered SQL parser for advanced join relationship extraction."""
    
    def __init__(self, config: Dict):
        """Initialize LLM SQL parser."""
        self.config = config
        self.schema_file = config.get('schema_file')
        self.api_key = config.get('api_key')
        self.llm_model = config.get('model', 'gemini-2.0-flash-001')
        
        # Load schema
        self.schema_data = self._load_schema()
        
        # Initialize Gemini
        self._initialize_llm()
        
        # Cache for similar queries
        self._query_cache = {}
        
        logger.info(f"Initialized LLM SQL parser with {len(self.schema_data)} tables")
    
    def _load_schema(self) -> Dict:
        """Load schema from JSON file."""
        try:
            with open(self.schema_file, 'r') as f:
                schema = json.load(f)
            
            logger.info(f"Loaded schema: {len(schema)} tables")
            return schema
            
        except Exception as e:
            logger.error(f"Error loading schema: {e}")
            raise
    
    def _initialize_llm(self):
        """Initialize Gemini LLM client."""
        try:
            if self.api_key:
                genai.configure(api_key=self.api_key)
            
            # Using generation config for structured output
            self.model = genai.GenerativeModel(
                model_name=self.llm_model,
                generation_config={
                    "temperature": 0.1,
                    "max_output_tokens": 2048,
                    "response_mime_type": "application/json"
                }
            )
            
            logger.info(f"Initialized Gemini model: {self.llm_model}")
            
        except Exception as e:
            logger.error(f"Error initializing LLM: {e}")
            raise
    
    def extract_joins_from_sql(self, sql: str) -> List[Dict]:
        """Extract join relationships from SQL using LLM analysis."""
        try:
            # Check cache first
            cache_key = hash(sql.strip())
            if cache_key in self._query_cache:
                return self._query_cache[cache_key]
            
            # Build comprehensive prompt
            prompt = self._build_llm_prompt(sql)
            
            # Call LLM
            response = self._call_llm(prompt)
            
            # Parse and validate response
            joins = self._parse_llm_response(response)
            
            # Validate against schema
            validated_joins = self._validate_joins(joins)
            
            # Cache result
            self._query_cache[cache_key] = validated_joins
            
            logger.info(f"Extracted {len(validated_joins)} validated joins")
            return validated_joins
            
        except Exception as e:
            logger.error(f"Error in LLM SQL parsing: {e}", exc_info=True)
            return []
    
    def _build_llm_prompt(self, sql: str) -> str:
        """Build comprehensive prompt for LLM analysis."""
        schema_formatted = self._format_schema_for_llm()
        
        prompt = f"""
You are an expert SQL analyst. Analyze the given SQL query and extract join relationships between database tables.

SCHEMA (full table names with columns):
{schema_formatted}

TASK:
1. Trace all join relationships in the SQL query
2. Handle CTE (Common Table Expression) column propagation - identify which real tables CTE columns come from
3. Extract only relationships between REAL database tables, exclude CTEs
4. Focus on the actual join conditions in ON clauses
5. Resolve full table names including project and dataset
6. Validate columns exist in the real schema

SQL TO ANALYZE:
```sql
{sql}
```

OUTPUT FORMAT (JSON):
{{
  "joins": [
    {{
      "table1": "full.table.name.1",
      "column1": "column_name_1",
      "table2": "full.table.name.2", 
      "column2": "column_name_2",
      "join_type": "INNER|LEFT|RIGHT|FULL",
      "sql_fragment": "table1.column1 = table2.column2",
      "cte_path": "CTE chain if applicable (optional)",
      "source_tables": ["real.source.tables.that.contribute.to.this.join"],
      "confidence": 0.95
    }}
  ]
}}

RULES:
- Always use full table names from schema
- Exclude CTEs from table1/table2, but trace their column origins in source_tables
- Handle multi-level CTE chains
- Validate columns exist in the specified tables
- Set confidence based on clarity of the join
- Include join_type from SQL (INNER, LEFT, RIGHT, etc)
"""
        
        return prompt
    
    def _format_schema_for_llm(self) -> str:
        """Format schema information for LLM context."""
        lines = []
        for table, columns in self.schema_data.items():
            columns_str = ", ".join(columns[:10])
            if len(columns) > 10:
                columns_str += f"... (+{len(columns)-10} more)"
            lines.append(f"{table}: [{columns_str}]")
        
        return "\n".join(lines)
    
    def _call_llm(self, prompt: str) -> str:
        """Call LLM with the given prompt."""
        try:
            response = self.model.generate_content(prompt)
            return response.text
            
        except Exception as e:
            logger.error(f"Error calling LLM: {e}")
            raise
    
    def _parse_llm_response(self, response: str) -> List[Dict]:
        """Parse LLM JSON response into join objects."""
        try:
            # Clean response
            clean_response = response.strip()
            if clean_response.startswith('```json'):
                clean_response = clean_response[7:-3]
            elif clean_response.startswith('```'):
                clean_response = clean_response[3:-3]
            
            # Parse JSON
            parsed = json.loads(clean_response)
            
            if 'joins' not in parsed:
                logger.warning("No 'joins' key found in LLM response")
                return []
            
            joins = parsed['joins']
            if not isinstance(joins, list):
                logger.warning(f"Expected list of joins, got: {type(joins)}")
                return []
            
            logger.debug(f"LLM extracted {len(joins)} join relationships")
            return joins
            
        except json.JSONDecodeError as e:
            logger.error(f"Error parsing LLM JSON response: {e}")
            return []
        except Exception as e:
            logger.error(f"Error processing LLM response: {e}")
            return []
    
    def _validate_joins(self, joins: List[Dict]) -> List[Dict]:
        """Validate extracted joins against schema."""
        validated_joins = []
        
        for join in joins:
            try:
                table1 = join.get('table1')
                table2 = join.get('table2')
                column1 = join.get('column1')
                column2 = join.get('column2')
                
                validation_result = self._validate_table_column_pair(table1, column1, table2, column2)
                
                enhanced_join = {
                    **join,
                    'validated': validation_result['valid'],
                    'validation_errors': validation_result.get('errors', []),
                    'schema_matched': validation_result.get('matched', False)
                }
                
                if validation_result['valid']:
                    validated_joins.append(enhanced_join)
                else:
                    logger.debug(f"Invalid join excluded: {table1}.{column1} = {table2}.{column2}")
                    
            except Exception as e:
                logger.error(f"Error validating join: {e}")
                continue
        
        return validated_joins
    
    def _validate_table_column_pair(self, table1: str, column1: str, 
                                   table2: str, column2: str) -> Dict:
        """Validate that table and column pairs exist in schema."""
        errors = []
        
        # Validate table1 and column1
        if table1 not in self.schema_data:
            errors.append(f"Table1 '{table1}' not found in schema")
        elif column1 not in self.schema_data[table1]:
            errors.append(f"Column1 '{column1}' not found in table '{table1}'")
        
        # Validate table2 and column2
        if table2 not in self.schema_data:
            errors.append(f"Table2 '{table2}' not found in schema")
        elif column2 not in self.schema_data[table2]:
            errors.append(f"Column2 '{column2}' not found in table '{table2}'")
        
        return {
            'valid': len(errors) == 0,
            'errors': errors,
            'matched': len(errors) == 0
        }
    
    def batch_extract_joins(self, sql_queries: List[str]) -> List[Dict]:
        """Process multiple SQL queries efficiently."""
        all_joins = []
        
        logger.info(f"Processing {len(sql_queries)} SQL queries with LLM")
        
        for i, sql in enumerate(sql_queries):
            try:
                joins = self.extract_joins_from_sql(sql)
                
                for join in joins:
                    join['query_index'] = i
                    join['total_queries'] = len(sql_queries)
                
                all_joins.extend(joins)
                
            except Exception as e:
                logger.error(f"Error processing query {i+1}: {e}")
                continue
        
        logger.info(f"Extracted {len(all_joins)} total joins from {len(sql_queries)} queries")
        return all_joins
    
    def get_parser_summary(self) -> Dict:
        """Get summary of parser status and capabilities."""
        return {
            'model': self.llm_model,
            'schema_tables': len(self.schema_data),
            'schema_file': str(self.schema_file),
            'cache_size': len(self._query_cache),
            'capabilities': [
                'CTE column lineage tracing',
                'Full table name resolution',  
                'Complex nested queries',
                'Schema validation',
                'Join type detection',
                'Confidence scoring'
            ]
        }
