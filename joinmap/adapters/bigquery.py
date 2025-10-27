"""
BigQuery adapter implementation for joinmap.

This module provides the BigQuery-specific implementation of the database adapter interface,
leveraging BigQuery's APPROX_COUNT_DISTINCT, TABLESAMPLE SYSTEM, and other warehouse features.
"""

import fnmatch
import logging
from typing import Any, Dict, List, Optional

import pandas as pd
from google.cloud import bigquery
from google.cloud.bigquery import Client
from google.cloud.exceptions import GoogleCloudError

from .base import DBAdapter

logger = logging.getLogger(__name__)


class BigQueryAdapter(DBAdapter):
    """BigQuery adapter for joinmap."""

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize BigQuery adapter.

        Args:
            config: Configuration dictionary with keys:
                - project: GCP project ID
                - dataset: Optional default dataset
                - credentials_path: Optional path to service account JSON
                - location: Optional BigQuery location (default: "US")
        """
        super().__init__(config)
        self.project = config.get("project")  # Billing project
        self.data_project = config.get("data_project", self.project)  # Project containing the dataset
        self.dataset = config.get("dataset")
        self.location = config.get("location", "US")
        self.credentials_path = config.get("credentials_path")
        self._client: Optional[Client] = None

    def __enter__(self):
        """Context manager entry - establish connection."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - cleanup connection."""
        self.disconnect()

    def connect(self) -> None:
        """Establish connection to BigQuery."""
        try:
            # If credentials_path is set, check if it's a service account file
            # by trying to read it. If it fails or is an ADC file, fall back to default credentials.
            if self.credentials_path:
                try:
                    import json
                    with open(self.credentials_path) as f:
                        cred_data = json.load(f)
                    # Check if it's a service account file (has client_email field)
                    if "client_email" in cred_data and "private_key" in cred_data:
                        self._client = bigquery.Client.from_service_account_json(
                            self.credentials_path,
                            project=self.project,
                            location=self.location
                        )
                        logger.info(f"Using service account credentials from {self.credentials_path}")
                    else:
                        # It's an ADC file or other format, use default credentials
                        self._client = bigquery.Client(
                            project=self.project,
                            location=self.location
                        )
                        logger.info("Using application default credentials")
                except Exception as cred_error:
                    # If we can't read the file or parse it, fall back to default credentials
                    logger.warning(f"Could not load credentials from {self.credentials_path}: {cred_error}")
                    logger.info("Falling back to application default credentials")
                    self._client = bigquery.Client(
                        project=self.project,
                        location=self.location
                    )
            else:
                self._client = bigquery.Client(
                    project=self.project,
                    location=self.location
                )
                logger.info("Using application default credentials")

            logger.info(f"Connected to BigQuery project: {self.project}")
        except GoogleCloudError as e:
            logger.error(f"Failed to connect to BigQuery: {e}")
            raise

    def disconnect(self) -> None:
        """Close BigQuery connection."""
        if self._client:
            self._client.close()
            self._client = None
            logger.info("Disconnected from BigQuery")

    def query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
        """
        Execute a SQL query and return results as a DataFrame.

        Args:
            sql: SQL query string
            params: Optional parameters for parameterized queries

        Returns:
            Query results as a pandas DataFrame
        """
        if not self._client:
            raise RuntimeError("Not connected to BigQuery. Call connect() first.")

        try:
            job_config = bigquery.QueryJobConfig()
            if params:
                # Convert params to BigQuery query parameters
                query_parameters = []
                for key, value in params.items():
                    param_type = self._infer_param_type(value)
                    query_parameters.append(
                        bigquery.ScalarQueryParameter(key, param_type, value)
                    )
                job_config.query_parameters = query_parameters

            logger.debug(f"Executing query: {sql[:200]}...")
            query_job = self._client.query(sql, job_config=job_config)
            df = query_job.to_dataframe()
            logger.debug(f"Query returned {len(df)} rows")
            return df
        except GoogleCloudError as e:
            logger.error(f"Query failed: {e}")
            raise

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> None:
        """
        Execute a SQL statement without returning results.

        Args:
            sql: SQL statement string
            params: Optional parameters for parameterized queries
        """
        # For BigQuery, execute is the same as query but we don't return results
        self.query(sql, params)

    def list_tables(
        self,
        schema: Optional[str] = None,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None
    ) -> List[Dict[str, str]]:
        """
        List all tables in BigQuery dataset(s).

        Args:
            schema: Optional dataset name (uses default dataset if not provided)
            include_patterns: Optional list of glob patterns to include
            exclude_patterns: Optional list of glob patterns to exclude

        Returns:
            List of dicts with keys: 'schema', 'table', 'full_name'
        """
        if not self._client:
            raise RuntimeError("Not connected to BigQuery. Call connect() first.")

        dataset_id = schema or self.dataset
        if not dataset_id:
            raise ValueError("No dataset specified and no default dataset configured")

        try:
            # Use data_project for table references (may be different from billing project)
            dataset_ref = f"{self.data_project}.{dataset_id}"
            tables = self._client.list_tables(dataset_ref)

            result = []
            for table in tables:
                table_name = table.table_id
                # Use data_project in fully qualified table names
                full_name = f"{self.data_project}.{dataset_id}.{table_name}"

                # Apply include patterns
                if include_patterns:
                    if not any(fnmatch.fnmatch(table_name, pattern) for pattern in include_patterns):
                        continue

                # Apply exclude patterns
                if exclude_patterns:
                    if any(fnmatch.fnmatch(table_name, pattern) for pattern in exclude_patterns):
                        continue

                result.append({
                    "schema": dataset_id,
                    "table": table_name,
                    "full_name": full_name
                })

            logger.info(f"Found {len(result)} tables in dataset {dataset_id}")
            return result
        except GoogleCloudError as e:
            logger.error(f"Failed to list tables: {e}")
            raise

    def get_table_schema(self, table: str, schema: Optional[str] = None) -> pd.DataFrame:
        """
        Get schema information for a BigQuery table.

        Args:
            table: Table name
            schema: Optional dataset name

        Returns:
            DataFrame with columns: column_name, data_type, is_nullable
        """
        if not self._client:
            raise RuntimeError("Not connected to BigQuery. Call connect() first.")

        dataset_id = schema or self.dataset
        if not dataset_id:
            raise ValueError("No dataset specified and no default dataset configured")

        try:
            # Use data_project for table references
            table_ref = f"{self.data_project}.{dataset_id}.{table}"
            table_obj = self._client.get_table(table_ref)

            schema_data = []
            for field in table_obj.schema:
                schema_data.append({
                    "column_name": field.name,
                    "data_type": field.field_type,
                    "is_nullable": field.mode != "REQUIRED"
                })

            return pd.DataFrame(schema_data)
        except GoogleCloudError as e:
            logger.error(f"Failed to get table schema: {e}")
            raise

    def approx_count_distinct(
        self,
        table: str,
        column: str,
        schema: Optional[str] = None
    ) -> int:
        """
        Get approximate count of distinct values using APPROX_COUNT_DISTINCT.

        Args:
            table: Table name
            column: Column name
            schema: Optional dataset name

        Returns:
            Approximate distinct count
        """
        full_table = self.get_full_table_name(table, schema)
        quoted_col = self.quote_identifier(column)

        sql = f"""
        SELECT APPROX_COUNT_DISTINCT({quoted_col}) as distinct_count
        FROM {full_table}
        """

        df = self.query(sql)
        return int(df.iloc[0]["distinct_count"])

    def supports_approximate_functions(self) -> bool:
        """
        BigQuery supports APPROX_COUNT_DISTINCT natively.
        
        Returns:
            True - BigQuery has excellent approximate functions
        """
        return True

    def sample_distinct(
        self,
        table: str,
        column: str,
        k: int,
        schema: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Sample k distinct values from a column using TABLESAMPLE SYSTEM.

        Args:
            table: Table name
            column: Column name
            k: Number of distinct values to sample
            schema: Optional dataset name

        Returns:
            DataFrame with sampled distinct values
        """
        full_table = self.get_full_table_name(table, schema)
        quoted_col = self.quote_identifier(column)

        # Use TABLESAMPLE SYSTEM with DISTINCT and LIMIT
        # TABLESAMPLE SYSTEM samples a percentage of blocks, not rows
        sql = f"""
        SELECT DISTINCT {quoted_col}
        FROM {full_table} TABLESAMPLE SYSTEM (10 PERCENT)
        WHERE {quoted_col} IS NOT NULL
        LIMIT {k}
        """

        return self.query(sql)

    def supports_tablesample(self) -> bool:
        """BigQuery supports TABLESAMPLE SYSTEM."""
        return True

    def quote_identifier(self, identifier: str) -> str:
        """
        Quote an identifier using BigQuery backticks.

        Args:
            identifier: The identifier to quote

        Returns:
            Backtick-quoted identifier
        """
        # Remove existing backticks if present
        identifier = identifier.strip("`")
        return f"`{identifier}`"

    def get_full_table_name(self, table: str, schema: Optional[str] = None) -> str:
        """
        Get fully qualified table name in BigQuery format.

        Args:
            table: Table name
            schema: Optional dataset name

        Returns:
            Fully qualified table name: `project.dataset.table`
        """
        dataset_id = schema or self.dataset
        if not dataset_id:
            raise ValueError("No dataset specified and no default dataset configured")

        # Quote each component (use data_project for cross-project queries)
        project_quoted = self.quote_identifier(self.data_project)
        dataset_quoted = self.quote_identifier(dataset_id)
        table_quoted = self.quote_identifier(table)

        return f"{project_quoted}.{dataset_quoted}.{table_quoted}"

    def _infer_param_type(self, value: Any) -> str:
        """
        Infer BigQuery parameter type from Python value.

        Args:
            value: Python value

        Returns:
            BigQuery type string
        """
        if isinstance(value, bool):
            return "BOOL"
        elif isinstance(value, int):
            return "INT64"
        elif isinstance(value, float):
            return "FLOAT64"
        elif isinstance(value, str):
            return "STRING"
        else:
            return "STRING"  # Default fallback
