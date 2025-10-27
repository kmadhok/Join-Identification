"""
Overlap probe for quick validation of candidate pairs.

This module performs cheap semi-join probes to quickly validate whether candidate
column pairs have any actual overlap before running expensive metrics queries.
"""

import logging
from pathlib import Path
from typing import Dict

import pandas as pd
from tqdm import tqdm

from joinmap.adapters.base import DBAdapter

logger = logging.getLogger(__name__)


class OverlapProbe:
    """
    Performs cheap overlap probes on candidate column pairs.

    Samples N distinct values from column A and tests if any exist in column B
    using efficient semi-join or IN queries.
    """

    def __init__(self, db: DBAdapter, config: Dict, output_dir: str):
        """
        Initialize the overlap probe.

        Args:
            db: Database adapter
            config: Configuration dictionary
            output_dir: Output directory for results
        """
        self.db = db
        self.config = config
        self.output_dir = output_dir

        self.sample_size = config.get("probes", {}).get("sample_distinct_per_col", 200)
        self.require_hits = config.get("probes", {}).get("require_hits", 1)

        # Load sampling configuration
        self.sample_rows = config.get("profiling", {}).get("sample_rows", 0)

        # Load row counts from column profiles for sampling decisions
        self.table_row_counts = {}
        try:
            from pathlib import Path
            profiles_path = Path(output_dir) / "column_profiles.csv"
            if profiles_path.exists():
                profiles_df = pd.read_csv(profiles_path)
                # Group by table and take max row_count (should be same for all columns in a table)
                for _, row in profiles_df.iterrows():
                    table_key = f"{row['schema']}.{row['table']}"
                    self.table_row_counts[table_key] = int(row['row_count'])
                logger.info(f"Loaded row counts for {len(self.table_row_counts)} tables for sampling")
        except Exception as e:
            logger.warning(f"Could not load row counts for sampling: {e}")

    def run(self, candidate_df: pd.DataFrame) -> pd.DataFrame:
        """
        Run overlap probes on all candidate pairs.

        Args:
            candidate_df: DataFrame with candidate pairs from blocker

        Returns:
            DataFrame with shortlisted pairs that have overlap
        """
        logger.info(f"Probing {len(candidate_df)} candidate pairs for overlap...")

        shortlist = []

        for _, row in tqdm(candidate_df.iterrows(), total=len(candidate_df), desc="Probing overlaps"):
            try:
                overlap_count = self._probe_pair(
                    table1=row["table1"],
                    schema1=row["schema1"],
                    column1=row["column1"],
                    table2=row["table2"],
                    schema2=row["schema2"],
                    column2=row["column2"]
                )

                if overlap_count >= self.require_hits:
                    shortlist.append({
                        "table1": row["table1"],
                        "schema1": row["schema1"],
                        "column1": row["column1"],
                        "dtype1": row["dtype1"],
                        "table2": row["table2"],
                        "schema2": row["schema2"],
                        "column2": row["column2"],
                        "dtype2": row["dtype2"],
                        "block_type": row["block_type"],
                        "name_score": row["name_score"],
                        "probe_overlap_count": overlap_count
                    })

            except Exception as e:
                logger.warning(
                    f"Failed to probe {row['table1']}.{row['column1']} <-> "
                    f"{row['table2']}.{row['column2']}: {e}"
                )

        # Convert to DataFrame
        shortlist_df = pd.DataFrame(shortlist)

        # Save to CSV
        output_path = Path(self.output_dir) / "shortlisted_pairs.csv"
        shortlist_df.to_csv(output_path, index=False)

        logger.info(
            f"Shortlisted {len(shortlist_df)} pairs with overlap "
            f"({len(shortlist_df)/len(candidate_df)*100:.1f}% of candidates)"
        )

        return shortlist_df

    def _get_sample_clause(self, table: str, schema: str) -> str:
        """
        Get TABLESAMPLE clause for a table if sampling is needed.

        Args:
            table: Table name
            schema: Schema name

        Returns:
            TABLESAMPLE clause string or empty string
        """
        if self.sample_rows <= 0:
            return ""

        table_key = f"{schema}.{table}"
        row_count = self.table_row_counts.get(table_key, 0)

        # Disable sampling for now - BigQuery TABLESAMPLE has too many restrictions:
        # - Cannot be used inside IN subqueries
        # - Cannot be referenced more than once
        # We'll rely on BigQuery's query optimization instead
        return ""

        # Only sample very large tables (> 1M rows) to avoid BigQuery sampling restrictions
        # For tables < 1M rows, the query will be fast enough without sampling
        MIN_ROWS_FOR_SAMPLING = 1_000_000

        if row_count == 0 or row_count < MIN_ROWS_FOR_SAMPLING:
            return ""

        # Calculate sample percentage
        sample_pct = (self.sample_rows / row_count) * 100

        # Ensure minimum of 0.1% to avoid BigQuery errors
        sample_pct = max(0.1, sample_pct)

        # Cap at 100%
        sample_pct = min(100.0, sample_pct)

        logger.debug(f"Applying {sample_pct:.3f}% sampling to {table_key} ({row_count:,} rows)")

        # Return with leading space for SQL concatenation
        return f" TABLESAMPLE SYSTEM ({sample_pct:.3f} PERCENT)"

    def _probe_pair(
        self,
        table1: str,
        schema1: str,
        column1: str,
        table2: str,
        schema2: str,
        column2: str
    ) -> int:
        """
        Probe overlap between two columns.

        Samples distinct values from column1 and checks how many exist in column2.

        Args:
            table1, schema1, column1: First column info
            table2, schema2, column2: Second column info

        Returns:
            Number of sampled values from column1 that exist in column2
        """
        # Get full table names
        full_table1 = self.db.get_full_table_name(table1, schema1)
        full_table2 = self.db.get_full_table_name(table2, schema2)

        # Quote columns
        quoted_col1 = self.db.quote_identifier(column1)
        quoted_col2 = self.db.quote_identifier(column2)

        # Get sample clauses for large tables
        sample1 = self._get_sample_clause(table1, schema1)
        sample2 = self._get_sample_clause(table2, schema2)

        # When sampling, wrap in subquery
        table1_ref = f"(SELECT * FROM {full_table1}{sample1})" if sample1 else full_table1
        table2_ref = f"(SELECT * FROM {full_table2}{sample2})" if sample2 else full_table2

        # Sample distinct values from column1
        sample_sql = f"""
        SELECT DISTINCT {quoted_col1} AS value
        FROM {table1_ref}
        WHERE {quoted_col1} IS NOT NULL
        LIMIT {self.sample_size}
        """

        sample_df = self.db.query(sample_sql)

        if len(sample_df) == 0:
            return 0

        # Check overlap using IN clause (efficient for small samples)
        # Build IN list
        values = sample_df["value"].tolist()

        # Create IN clause with proper escaping
        if all(isinstance(v, (int, float)) for v in values):
            # Numeric values
            in_clause = ",".join(str(v) for v in values)
        else:
            # String values - need to escape
            escaped_values = []
            for v in values:
                if isinstance(v, str):
                    # Escape single quotes
                    escaped = v.replace("'", "''")
                    escaped_values.append(f"'{escaped}'")
                else:
                    escaped_values.append(str(v))
            in_clause = ",".join(escaped_values)

        # Count matches with sampling on table2
        overlap_sql = f"""
        SELECT COUNT(*) AS overlap_count
        FROM (
            SELECT DISTINCT {quoted_col1} AS value
            FROM {table1_ref}
            WHERE {quoted_col1} IS NOT NULL
            LIMIT {self.sample_size}
        ) sample
        WHERE value IN (
            SELECT DISTINCT {quoted_col2}
            FROM {table2_ref}
            WHERE {quoted_col2} IS NOT NULL
        )
        """

        result_df = self.db.query(overlap_sql)
        overlap_count = int(result_df.iloc[0]["overlap_count"])

        logger.debug(
            f"Probe {table1}.{column1} <-> {table2}.{column2}: "
            f"{overlap_count}/{len(sample_df)} overlap"
        )

        return overlap_count
