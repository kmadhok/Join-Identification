"""
Column profiler for joinmap.

This module profiles columns across all tables to gather statistics like row count,
distinct count, null count, and data types. All heavy computation is pushed down to the database.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from tqdm import tqdm

from joinmap.adapters.base import DBAdapter

logger = logging.getLogger(__name__)


class ColumnProfiler:
    """
    Profiles columns across tables to gather statistics for join discovery.

    Uses SQL pushdown for all statistics gathering. Skips low-cardinality columns
    based on configurable thresholds.
    """

    def __init__(self, db: DBAdapter, config: Dict[str, Any]):
        """
        Initialize the column profiler.

        Args:
            db: Database adapter instance
            config: Configuration dictionary with profiling settings:
                - min_distinct_keep: Minimum distinct values to keep a column (default: 10)
                - use_approx_distinct: Use approximate distinct count (default: True)
                - sample_rows: Number of rows to sample (0 = full scan, default: 0)
        """
        self.db = db
        self.config = config
        self.min_distinct_keep = config.get("profiling", {}).get("min_distinct_keep", 10)
        self.use_approx_distinct = config.get("profiling", {}).get("use_approx_distinct", True)
        self.sample_rows = config.get("profiling", {}).get("sample_rows", 0)

    def run(self, output_dir: str) -> pd.DataFrame:
        """
        Run column profiling on all tables.

        Args:
            output_dir: Directory to save profiling results

        Returns:
            DataFrame with column profiles
        """
        logger.info("Starting column profiling...")

        # Use database connection context
        with self.db:
            # List all tables
            include_patterns = self.config.get("include_tables")
            exclude_patterns = self.config.get("exclude_tables")

            tables = self.db.list_tables(
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns
            )

            if not tables:
                logger.warning("No tables found to profile")
                return pd.DataFrame()

            logger.info(f"Found {len(tables)} tables to profile")

            # Profile each table
            all_profiles = []
            for table_info in tqdm(tables, desc="Profiling tables"):
                table_profiles = self._profile_table(
                    table_info["table"],
                    table_info["schema"]
                )
                all_profiles.extend(table_profiles)

            # Convert to DataFrame
            profile_df = pd.DataFrame(all_profiles)

            # Save to CSV
            output_path = Path(output_dir) / "column_profiles.csv"
            output_path.parent.mkdir(parents=True, exist_ok=True)
            profile_df.to_csv(output_path, index=False)
            logger.info(f"Saved column profiles to {output_path}")

            return profile_df

    def _profile_table(self, table: str, schema: str) -> List[Dict[str, Any]]:
        """
        Profile all columns in a single table.

        Args:
            table: Table name
            schema: Schema/dataset name

        Returns:
            List of column profile dictionaries
        """
        full_table = self.db.get_full_table_name(table, schema)
        logger.debug(f"Profiling table: {full_table}")

        try:
            # Get table schema
            schema_df = self.db.get_table_schema(table, schema)

            profiles = []
            for _, col_info in schema_df.iterrows():
                column = col_info["column_name"]
                data_type = col_info["data_type"]
                is_nullable = col_info["is_nullable"]

                # Only profile columns likely to be keys
                if not self._is_candidate_key_column(data_type):
                    logger.debug(f"Skipping non-key column: {table}.{column} ({data_type})")
                    continue

                # Profile the column
                profile = self._profile_column(table, schema, column, data_type, is_nullable)
                if profile:
                    profiles.append(profile)

            return profiles

        except Exception as e:
            logger.error(f"Failed to profile table {full_table}: {e}")
            return []

    def _profile_column(
        self,
        table: str,
        schema: str,
        column: str,
        data_type: str,
        is_nullable: bool
    ) -> Optional[Dict[str, Any]]:
        """
        Profile a single column.

        Args:
            table: Table name
            schema: Schema/dataset name
            column: Column name
            data_type: Column data type
            is_nullable: Whether column is nullable

        Returns:
            Column profile dictionary or None if column should be skipped
        """
        full_table = self.db.get_full_table_name(table, schema)
        quoted_col = self.db.quote_identifier(column)

        try:
            # Build profiling query
            sql = f"""
            SELECT
                COUNT(*) AS row_count,
                COUNT(DISTINCT {quoted_col}) AS distinct_count,
                SUM(CASE WHEN {quoted_col} IS NULL THEN 1 ELSE 0 END) AS null_count
            FROM {full_table}
            """

            # Add sampling if configured
            if self.sample_rows > 0:
                if self.db.supports_tablesample():
                    sql += f" TABLESAMPLE SYSTEM (10 PERCENT)"

            df = self.db.query(sql)
            row = df.iloc[0]

            row_count = int(row["row_count"])
            distinct_count = int(row["distinct_count"])
            null_count = int(row["null_count"])

            # Use approximate distinct count if enabled
            if self.use_approx_distinct and self.db.supports_approx_distinct():
                try:
                    distinct_count = self.db.approx_count_distinct(table, column, schema)
                except Exception as e:
                    logger.warning(f"Failed to get approx distinct for {table}.{column}: {e}")
                    # Fall back to exact count from previous query

            # Skip low-cardinality columns (unless they look like lookup codes)
            if distinct_count < self.min_distinct_keep:
                if row_count >= 1_000_000 and not self._looks_like_lookup(column):
                    logger.debug(
                        f"Skipping low-cardinality column: {table}.{column} "
                        f"(distinct={distinct_count}, rows={row_count})"
                    )
                    return None

            # Calculate derived metrics
            null_rate = null_count / row_count if row_count > 0 else 0.0
            is_unique = (distinct_count == row_count) and row_count > 0

            profile = {
                "schema": schema,
                "table": table,
                "column": column,
                "data_type": data_type,
                "is_nullable": is_nullable,
                "row_count": row_count,
                "distinct_count": distinct_count,
                "null_count": null_count,
                "null_rate": round(null_rate, 4),
                "is_unique": is_unique,
                "full_table": full_table
            }

            logger.debug(
                f"Profiled {table}.{column}: rows={row_count:,}, "
                f"distinct={distinct_count:,}, nulls={null_count:,}"
            )

            return profile

        except Exception as e:
            logger.error(f"Failed to profile column {table}.{column}: {e}")
            return None

    def _is_candidate_key_column(self, data_type: str) -> bool:
        """
        Check if a column data type suggests it could be a key.

        Args:
            data_type: BigQuery data type

        Returns:
            True if column could be a key
        """
        # Normalize type (remove precision, scale, handle complex types)
        normalized_type = data_type.split("(")[0].split("<")[0].upper()

        # Skip complex types (ARRAY, STRUCT, GEOGRAPHY, JSON, etc.)
        # These cannot be used as join keys
        excluded_types = {"ARRAY", "STRUCT", "GEOGRAPHY", "JSON"}
        if normalized_type in excluded_types:
            return False

        # BigQuery data types that can be keys
        key_types = {
            "INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC",
            "STRING", "BYTES", "DATE", "DATETIME", "TIMESTAMP", "TIME", "BOOL"
        }

        return normalized_type in key_types

    def _looks_like_lookup(self, column_name: str) -> bool:
        """
        Check if column name suggests it's a lookup/code field.

        Args:
            column_name: Column name

        Returns:
            True if it looks like a lookup column
        """
        lookup_patterns = [
            "status", "code", "type", "category", "flag",
            "state", "level", "grade", "priority"
        ]

        column_lower = column_name.lower()
        return any(pattern in column_lower for pattern in lookup_patterns)
