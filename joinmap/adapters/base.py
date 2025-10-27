"""
Base database adapter interface for joinmap.

This module defines the abstract interface that all database adapters must implement.
SQL pushdown is the primary execution strategy - heavy computation happens in the database,
Python only orchestrates and processes aggregated metrics.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Union
import pandas as pd


class DBAdapter(ABC):
    """
    Abstract base class for database adapters.

    All database-specific implementations (BigQuery, Snowflake, Postgres) must
    inherit from this class and implement all abstract methods.
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize the database adapter.

        Args:
            config: Configuration dictionary containing connection parameters
        """
        self.config = config
        self._connection = None

    @abstractmethod
    def connect(self) -> None:
        """Establish connection to the database."""
        pass

    @abstractmethod
    def disconnect(self) -> None:
        """Close the database connection."""
        pass

    @abstractmethod
    def query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
        """
        Execute a SQL query and return results as a DataFrame.

        Args:
            sql: SQL query string
            params: Optional parameters for parameterized queries

        Returns:
            Query results as a pandas DataFrame
        """
        pass

    @abstractmethod
    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> None:
        """
        Execute a SQL statement without returning results.

        Args:
            sql: SQL statement string
            params: Optional parameters for parameterized queries
        """
        pass

    @abstractmethod
    def list_tables(
        self,
        schema: Optional[str] = None,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None
    ) -> List[Dict[str, str]]:
        """
        List all tables in the database or schema.

        Args:
            schema: Optional schema/dataset name to filter tables
            include_patterns: Optional list of glob patterns to include (e.g., ["sales.*", "dim_*"])
            exclude_patterns: Optional list of glob patterns to exclude (e.g., ["*_staging", "*_tmp"])

        Returns:
            List of dicts with keys: 'schema', 'table', 'full_name'
        """
        pass

    @abstractmethod
    def get_table_schema(self, table: str, schema: Optional[str] = None) -> pd.DataFrame:
        """
        Get schema information for a table.

        Args:
            table: Table name
            schema: Optional schema/dataset name

        Returns:
            DataFrame with columns: column_name, data_type, is_nullable
        """
        pass

    @abstractmethod
    def approx_count_distinct(self, table: str, column: str, schema: Optional[str] = None) -> int:
        """
        Get approximate count of distinct values in a column.

        Uses database-specific functions like:
        - BigQuery: APPROX_COUNT_DISTINCT()
        - Snowflake: APPROX_COUNT_DISTINCT() or HLL_ACCUMULATE()
        - Postgres: HyperLogLog extension if available, otherwise exact COUNT(DISTINCT)

        Args:
            table: Table name
            column: Column name
            schema: Optional schema/dataset name

        Returns:
            Approximate distinct count
        """
        pass

    @abstractmethod
    def supports_approximate_functions(self) -> bool:
        """
        Check if the database supports approximate functions like APPROX_COUNT_DISTINCT.
        
        Returns:
            True if database has native approximate functions, False otherwise
        """
        pass

    @abstractmethod
    def sample_distinct(
        self,
        table: str,
        column: str,
        k: int,
        schema: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Sample k distinct values from a column.

        Uses database-specific sampling methods:
        - BigQuery: TABLESAMPLE SYSTEM or APPROX_TOP_K_DISTINCT
        - Snowflake: SAMPLE
        - Postgres: TABLESAMPLE

        Args:
            table: Table name
            column: Column name
            k: Number of distinct values to sample
            schema: Optional schema/dataset name

        Returns:
            DataFrame with sampled distinct values
        """
        pass

    @abstractmethod
    def supports_tablesample(self) -> bool:
        """
        Check if the database supports TABLESAMPLE clause.

        Returns:
            True if TABLESAMPLE is supported, False otherwise
        """
        pass

    @abstractmethod
    def quote_identifier(self, identifier: str) -> str:
        """
        Quote an identifier (table, column, schema) appropriately for the database.

        Examples:
        - BigQuery: `project.dataset.table`
        - Snowflake: "SCHEMA"."TABLE"
        - Postgres: "schema"."table"

        Args:
            identifier: The identifier to quote

        Returns:
            Properly quoted identifier
        """
        pass

    @abstractmethod
    def get_full_table_name(self, table: str, schema: Optional[str] = None) -> str:
        """
        Get fully qualified table name.

        Args:
            table: Table name
            schema: Optional schema/dataset name

        Returns:
            Fully qualified table name (e.g., "project.dataset.table" for BigQuery)
        """
        pass

    def supports_approx_distinct(self) -> bool:
        """
        Check if the database supports approximate distinct count functions.

        Returns:
            True if approximate distinct is supported, False otherwise
        """
        return True  # Default: most modern warehouses support this

    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
        return False
