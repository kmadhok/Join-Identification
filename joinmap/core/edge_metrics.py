"""
Edge metrics engine for join discovery.

This module computes detailed metrics for each shortlisted column pair to assess
join quality: coverage, orphan rates, match ratios, uniqueness, etc.
All computation is pushed down to the database using SQL templates.
"""

import logging
from pathlib import Path
from typing import Dict, Optional, Tuple
import time

import pandas as pd
from jinja2 import Template
from tqdm import tqdm

from joinmap.adapters.base import DBAdapter
from joinmap.core.guardrails import GuardrailEngine, GuardrailConfig, ProcessingDecision, QueryTimeoutError

logger = logging.getLogger(__name__)


class EdgeMetricsEngine:
    """
    Computes detailed metrics for candidate column pairs.

    Uses SQL templates with Jinja2 to generate queries that compute:
    - Coverage (cov_a_in_b, cov_b_in_a)
    - Distinct counts
    - Row match ratios
    - Orphan counts and rates
    - Uniqueness flags
    - Null rates
    """

    def __init__(self, db: DBAdapter, config: Dict, output_dir: str):
        """
        Initialize the edge metrics engine.

        Args:
            db: Database adapter
            config: Configuration dictionary
            output_dir: Output directory for results
        """
        self.db = db
        self.config = config
        self.output_dir = output_dir

        # Load sampling configuration
        self.sample_rows = config.get("profiling", {}).get("sample_rows", 0)

        # Initialize robust guardrails
        guardrail_config = GuardrailConfig.from_dict(config)
        self.guardrails = GuardrailEngine(guardrail_config, {})
        
        # Load row counts from column profiles for guardrail analysis
        self.table_row_counts = {}
        try:
            profiles_path = Path(output_dir) / "column_profiles.csv"
            if profiles_path.exists():
                profiles_df = pd.read_csv(profiles_path)
                # Group by table and take max row_count (should be same for all columns in a table)
                for _, row in profiles_df.iterrows():
                    table_key = f"{row['schema']}.{row['table']}"
                    self.table_row_counts[table_key] = int(row['row_count'])
                logger.info(f"Loaded row counts for {len(self.table_row_counts)} tables for sampling")
        except Exception as e:
            logger.warning(f"Could not load row counts for guardrails: {e}")
        
        # Update guardrail engine with loaded row counts
        self.guardrails.table_row_counts = self.table_row_counts
        logger.info(f"Guardrails initialized covering {len(self.table_row_counts)} tables")

    def _get_table_row_count(self, table: str, schema: str) -> int:
        """Get row count for a table from loaded profile data."""
        table_key = f"{schema}.{table}"
        return self.table_row_counts.get(table_key, 0)

    def _get_row_product(self, table1: str, schema1: str, table2: str, schema2: str) -> int:
        """Calculate row product for a table pair."""
        rows1 = self._get_table_row_count(table1, schema1)
        rows2 = self._get_table_row_count(table2, schema2)
        return rows1 * rows2

    def _get_processing_tier(self, table1: str, schema1: str, table2: str, schema2: str) -> Tuple[str, int]:
        """
        Determine processing tier for a table pair.
        
        Returns:
            Tuple of (tier, row_product) where tier is 'exact', 'approximate', or 'skip'
        """
        row_product = self._get_row_product(table1, schema1, table2, schema2)
        
        if row_product == 0:
            logger.warning(f"Unknown row count for {table1} or {table2}, using approximate method")
            return 'approximate', row_product
            
        if row_product <= self.max_row_product_exact:
            return 'exact', row_product
        elif row_product <= self.max_row_product_approx:
            return 'approximate', row_product
        else:
            return 'skip', row_product

    def _should_skip_pair(self, table1: str, schema1: str, table2: str, schema2: str) -> bool:
        """Check if a pair should be skipped due to size constraints."""
        tier, row_product = self._get_processing_tier(table1, schema1, table2, schema2)
        
        if tier == 'skip':
            logger.warning(
                f"Skipping {schema1}.{table1} × {schema2}.{table2}: "
                f"row product {row_product:,} exceeds limit of {self.max_row_product_approx:,}"
            )
            return True
        return False

    def run(self, shortlist_df: pd.DataFrame) -> pd.DataFrame:
        """
        Compute metrics for all shortlisted pairs with tiered approach.

        Args:
            shortlist_df: DataFrame with shortlisted pairs from overlap probe

        Returns:
            DataFrame with all computed metrics
        """
        logger.info(f"Computing edge metrics for {len(shortlist_df)} pairs...")
        
        # Statistics
        stats = {
            'total': len(shortlist_df),
            'exact': 0,
            'approximate': 0, 
            'skipped': 0,
            'failed': 0,
            'succeeded': 0
        }

        edges = []
        for _, row in tqdm(shortlist_df.iterrows(), total=len(shortlist_df), desc="Computing metrics"):
            try:
                # Use guardrail engine to evaluate this pair
                decision = self.guardrails.evaluate_pair(
                    table1=row["table1"],
                    table2=row["table2"], 
                    column1=row["column1"],
                    column2=row["column2"],
                    schema1=row["schema1"],
                    schema2=row["schema2"]
                )
                
                # Update statistics based on guardrail decision
                if decision.should_skip():
                    stats['skipped'] += 1
                    logger.debug(f"Skipped per guardrails: {decision.reason}")
                    continue
                
                # Compute metrics with guardrail protection
                metrics = self._compute_metrics_with_guardrails(
                    table1=row["table1"],
                    schema1=row["schema1"],
                    column1=row["column1"],
                    table2=row["table2"],
                    schema2=row["schema2"],
                    column2=row["column2"],
                    name_score=row.get("name_score", 0.0),
                    decision=decision
                )

                if metrics:
                    metrics['processing_tier'] = decision.decision
                    metrics['row_product'] = decision.row_product
                    metrics['guardrail_decision'] = decision.decision
                    metrics['guardrail_reason'] = decision.reason
                    metrics['guardrail_confidence'] = decision.confidence
                    edges.append(metrics)
                    stats['succeeded'] += 1
                    
                    # Update guardrail stats
                    if decision.decision == 'exact':
                        stats['exact'] += 1
                    elif decision.decision == 'approximate':
                        stats['approximate'] += 1
                else:
                    stats['failed'] += 1
                    # Add to blacklist if processing failed
                    pair_id = f"{row['table1']}.{row['column1']} ↔ {row['table2']}.{row['column2']}"
                    self.guardrails.blacklist.add(pair_id)

            except Exception as e:
                logger.error(
                    f"Failed to compute metrics for {row['table1']}.{row['column1']} <-> "
                    f"{row['table2']}.{row['column2']}: {e}"
                )
                stats['failed'] += 1

        # Log comprehensive statistics including guardrail stats
        guardrail_stats = self.guardrails.get_statistics()
        logger.info(f"Processing completed: {stats['succeeded']}/{stats['total']} succeeded")
        logger.info(f"  Exact mode: {stats['exact']} pairs")
        logger.info(f"  Approximate mode: {stats['approximate']} pairs")
        logger.info(f"  Skipped: {stats['skipped']} pairs ({guardrail_stats['skip_rate']:.1%})")
        logger.info(f"  Failed: {stats['failed']} pairs")
        
        # Log guardrail summary
        self.guardrails.log_summary()
        
        # Export guardrail decisions for audit
        decisions_path = Path(self.output_dir) / "guardrail_decisions.csv"
        self.guardrails.export_decisions(decisions_path)

        # Convert to DataFrame
        edges_df = pd.DataFrame(edges)

        # Save to CSV
        output_path = Path(self.output_dir) / "column_edges.csv"
        edges_df.to_csv(output_path, index=False)

        logger.info(f"Computed metrics for {len(edges_df)} edges, saved to {output_path}")

        return edges_df

    def _compute_pair_metrics(
        self,
        table1: str,
        schema1: str,
        column1: str,
        table2: str,
        schema2: str,
        column2: str,
        name_score: float
    ) -> Optional[Dict]:
        """
        Compute all metrics for a single column pair.

        Args:
            table1, schema1, column1: First column info
            table2, schema2, column2: Second column info
            name_score: Name similarity score from blocker

        Returns:
            Dictionary with all metrics
        """
        # Get full table names and quoted columns
        full_table1 = self.db.get_full_table_name(table1, schema1)
        full_table2 = self.db.get_full_table_name(table2, schema2)
        quoted_col1 = self.db.quote_identifier(column1)
        quoted_col2 = self.db.quote_identifier(column2)

        # Initialize result
        result = {
            "table1": table1,
            "schema1": schema1,
            "column1": column1,
            "table2": table2,
            "schema2": schema2,
            "column2": column2,
            "name_score": round(name_score, 4)
        }

        try:
            # 1. Coverage stats (most important metrics)
            coverage_df = self._query_coverage_stats(
                table1, schema1, full_table1, quoted_col1,
                table2, schema2, full_table2, quoted_col2
            )
            if not coverage_df.empty:
                row = coverage_df.iloc[0]
                result.update({
                    "distinct_a": int(row["distinct_a"]),
                    "distinct_b": int(row["distinct_b"]),
                    "overlap_distinct": int(row["overlap_distinct"]),
                    "coverage_a_in_b": round(float(row["cov_a_in_b"]), 4),
                    "coverage_b_in_a": round(float(row["cov_b_in_a"]), 4)
                })

            # 2. Row match ratios
            match_df = self._query_row_match_ratios(
                table1, schema1, full_table1, quoted_col1,
                table2, schema2, full_table2, quoted_col2
            )
            if not match_df.empty:
                row = match_df.iloc[0]
                result.update({
                    "match_ratio_a": round(float(row["match_ratio_a"]), 4),
                    "match_ratio_b": round(float(row["match_ratio_b"]), 4),
                    "rows_a": int(row["rows_a"]),
                    "rows_b": int(row["rows_b"])
                })

            # 3. Orphan count (A → B direction)
            orphan_df = self._query_orphan_count(
                table1, schema1, full_table1, quoted_col1,
                table2, schema2, full_table2, quoted_col2
            )
            if not orphan_df.empty:
                row = orphan_df.iloc[0]
                result.update({
                    "orphan_count_a": int(row["orphan_count"]),
                    "orphan_rate_a": round(float(row["orphan_rate"]), 4)
                })

            # 4. Uniqueness check for both columns
            uniq_a_df = self._query_uniqueness(table1, schema1, full_table1, quoted_col1)
            if not uniq_a_df.empty:
                result["uniq_a"] = bool(uniq_a_df.iloc[0]["is_unique"])

            uniq_b_df = self._query_uniqueness(table2, schema2, full_table2, quoted_col2)
            if not uniq_b_df.empty:
                result["uniq_b"] = bool(uniq_b_df.iloc[0]["is_unique"])

            # 5. Null rates
            null_a_df = self._query_null_rate(table1, schema1, full_table1, quoted_col1)
            if not null_a_df.empty:
                result["null_rate_a"] = round(float(null_a_df.iloc[0]["null_rate"]), 4)

            null_b_df = self._query_null_rate(table2, schema2, full_table2, quoted_col2)
            if not null_b_df.empty:
                result["null_rate_b"] = round(float(null_b_df.iloc[0]["null_rate"]), 4)

            return result

        except Exception as e:
            logger.error(f"Error computing metrics: {e}")
            return None

    def _compute_metrics_with_guardrails(
        self,
        table1: str,
        schema1: str,
        column1: str,
        table2: str,
        schema2: str,
        column2: str,
        name_score: float,
        decision: ProcessingDecision
    ) -> Optional[Dict]:
        """
        Compute metrics for a pair with full guardrail protection.
        
        Args:
            table1, schema1, column1: First column info
            table2, schema2, column2: Second column info
            name_score: Name similarity score from blocker
            decision: Guardrail decision for this pair
            
        Returns:
            Dictionary with metrics or None if failed
        """
        query_description = f"{table1}.{column1} ↔ {table2}.{column2} ({decision.decision})"
        
        try:
            with self.guardrails.protected_query(decision, query_description):
                # Choose computation method based on guardrail decision
                if decision.decision == 'exact':
                    metrics = self._compute_pair_metrics_exact(
                        table1, schema1, column1, table2, schema2, column2, name_score
                    )
                elif decision.decision == 'approximate':
                    metrics = self._compute_pair_metrics_approximate(
                        table1, schema1, column1, table2, schema2, column2, name_score
                    )
                else:
                    logger.error(f"Invalid guardrail decision: {decision.decision}")
                    return None
                
                logger.debug(
                    f"{decision.decision.title()} mode completed: {query_description} "
                    f"({decision.row_product:,} product)"
                )
                
                return metrics
                
        except QueryTimeoutError as e:
            logger.error(f"Query timeout prevented for {query_description}: {e}")
            return None
            
        except Exception as e:
            logger.error(f"Guardrail-protected query failed for {query_description}: {e}")
            return None

    def _compute_pair_metrics_exact(
        self,
        table1: str, schema1: str, column1: str,
        table2: str, schema2: str, column2: str,
        name_score: float
    ) -> Optional[Dict]:
        """Compute exact metrics using the original method."""
        return self._compute_pair_metrics(
            table1, schema1, column1, table2, schema2, column2, name_score
        )

    def _compute_pair_metrics_approximate(
        self,
        table1: str, schema1: str, column1: str,
        table2: str, schema2: str, column2: str,
        name_score: float
    ) -> Optional[Dict]:
        """
        Compute approximate metrics for large table pairs using sampling and approximation.
        
        This method avoids expensive JOINs by:
        1. Using APPROX_COUNT_DISTINCT instead of exact COUNT DISTINCT
        2. Sampling values using application-level sampling instead of TABLESAMPLE
        3. Using lightweight overlap detection
        """
        try:
            # Get full table names and quoted columns
            full_table1 = self.db.get_full_table_name(table1, schema1)
            full_table2 = self.db.get_full_table_name(table2, schema2)
            quoted_col1 = self.db.quote_identifier(column1)
            quoted_col2 = self.db.quote_identifier(column2)

            # Initialize result
            result = {
                "table1": table1,
                "schema1": schema1,
                "column1": column1, 
                "table2": table2,
                "schema2": schema2,
                "column2": column2,
                "name_score": round(name_score, 4),
                "processing_method": "approximate"
            }

            # 1. Distinct counts (use approximate if available, exact otherwise)
            if hasattr(self.db, 'supports_approximate_functions') and self.db.supports_approximate_functions():
                distinct_df = self._query_approximate_distincts(
                    full_table1, quoted_col1, full_table2, quoted_col2
                )
            else:
                # Fallback to exact distinct counts for databases without approximate functions
                distinct_df = self._query_exact_distincts(
                    full_table1, quoted_col1, full_table2, quoted_col2
                )
            if not distinct_df.empty:
                row = distinct_df.iloc[0]
                result.update({
                    "distinct_a": int(row["distinct_a"]),
                    "distinct_b": int(row["distinct_b"]),
                })

            # 2. Lightweight overlap using sampling
            overlap_df = self._query_overlap_sampled(
                full_table1, quoted_col1, full_table2, quoted_col2
            )
            if not overlap_df.empty:
                row = overlap_df.iloc[0]
                result.update({
                    "overlap_distinct": int(row["overlap_distinct"]),
                    "coverage_a_in_b": round(float(row["cov_a_in_b"]), 4),
                    "coverage_b_in_a": round(float(row["cov_b_in_a"]), 4),
                })

            # 3. Approximate uniqueness checks
            uniq_a_df = self._query_approximate_uniqueness(full_table1, quoted_col1)
            if not uniq_a_df.empty:
                result["uniq_a"] = bool(uniq_a_df.iloc[0]["is_unique"])

            uniq_b_df = self._query_approximate_uniqueness(full_table2, quoted_col2)
            if not uniq_b_df.empty:
                result["uniq_b"] = bool(uniq_b_df.iloc[0]["is_unique"])

            # 4. Basic null rates (fast)
            null_a_df = self._query_null_rate(table1, schema1, full_table1, quoted_col1)
            if not null_a_df.empty:
                result["null_rate_a"] = round(float(null_a_df.iloc[0]["null_rate"]), 4)

            null_b_df = self._query_null_rate(table2, schema2, full_table2, quoted_col2)
            if not null_b_df.empty:
                result["null_rate_b"] = round(float(null_b_df.iloc[0]["null_rate"]), 4)

            # Note: approximate mode skips expensive orphan counts and exact match ratios
            result["orphan_count_a"] = None
            result["orphan_rate_a"] = None
            result["match_ratio_a"] = None
            result["match_ratio_b"] = None
            result["rows_a"] = None
            result["rows_b"] = None

            return result

        except Exception as e:
            logger.error(f"Error computing approximate metrics: {e}")
            return None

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

    def _query_coverage_stats(self, table1: str, schema1: str, full_table1: str, quoted_col1: str,
                               table2: str, schema2: str, full_table2: str, quoted_col2: str) -> pd.DataFrame:
        """Query coverage statistics with sampling."""
        sample1 = self._get_sample_clause(table1, schema1)
        sample2 = self._get_sample_clause(table2, schema2)

        # Create CTEs for sampled tables to avoid referencing same sample multiple times
        ctes = []
        table1_ref = full_table1
        table2_ref = full_table2

        if sample1:
            ctes.append(f"sampled_table1 AS (SELECT * FROM {full_table1}{sample1})")
            table1_ref = "sampled_table1"

        if sample2:
            ctes.append(f"sampled_table2 AS (SELECT * FROM {full_table2}{sample2})")
            table2_ref = "sampled_table2"

        cte_clause = "WITH " + ",\n".join(ctes) + ",\n" if ctes else "WITH "

        sql = f"""
        {cte_clause}distinct_counts AS (
          SELECT
            (SELECT COUNT(DISTINCT {quoted_col1})
             FROM {table1_ref}
             WHERE {quoted_col1} IS NOT NULL) AS distinct_a,
            (SELECT COUNT(DISTINCT {quoted_col2})
             FROM {table2_ref}
             WHERE {quoted_col2} IS NOT NULL) AS distinct_b,
            (SELECT COUNT(DISTINCT A.{quoted_col1})
             FROM {table1_ref} A
             JOIN {table2_ref} B ON A.{quoted_col1} = B.{quoted_col2}
             WHERE A.{quoted_col1} IS NOT NULL
               AND B.{quoted_col2} IS NOT NULL) AS overlap_distinct
        )
        SELECT
          distinct_a,
          distinct_b,
          overlap_distinct,
          SAFE_DIVIDE(overlap_distinct, distinct_a) AS cov_a_in_b,
          SAFE_DIVIDE(overlap_distinct, distinct_b) AS cov_b_in_a
        FROM distinct_counts
        """
        return self.db.query(sql)

    def _query_row_match_ratios(self, table1: str, schema1: str, full_table1: str, quoted_col1: str,
                                  table2: str, schema2: str, full_table2: str, quoted_col2: str) -> pd.DataFrame:
        """Query row match ratios with sampling."""
        sample1 = self._get_sample_clause(table1, schema1)
        sample2 = self._get_sample_clause(table2, schema2)

        # Create CTEs for sampled tables to avoid referencing same sample multiple times
        ctes = []
        table1_ref = full_table1
        table2_ref = full_table2

        if sample1:
            ctes.append(f"sampled_table1 AS (SELECT * FROM {full_table1}{sample1})")
            table1_ref = "sampled_table1"

        if sample2:
            ctes.append(f"sampled_table2 AS (SELECT * FROM {full_table2}{sample2})")
            table2_ref = "sampled_table2"

        cte_clause = "WITH " + ",\n".join(ctes) + ",\n" if ctes else "WITH "

        sql = f"""
        {cte_clause}row_counts AS (
          SELECT
            (SELECT COUNT(*) FROM {table1_ref}) AS rows_a,
            (SELECT COUNT(*) FROM {table2_ref}) AS rows_b,
            (SELECT COUNT(*)
             FROM {table1_ref} A
             WHERE A.{quoted_col1} IN (
               SELECT DISTINCT {quoted_col2}
               FROM {table2_ref}
               WHERE {quoted_col2} IS NOT NULL
             )) AS matched_rows_a,
            (SELECT COUNT(*)
             FROM {table2_ref} B
             WHERE B.{quoted_col2} IN (
               SELECT DISTINCT {quoted_col1}
               FROM {table1_ref}
               WHERE {quoted_col1} IS NOT NULL
             )) AS matched_rows_b
        )
        SELECT
          SAFE_DIVIDE(matched_rows_a, rows_a) AS match_ratio_a,
          SAFE_DIVIDE(matched_rows_b, rows_b) AS match_ratio_b,
          rows_a,
          rows_b
        FROM row_counts
        """
        return self.db.query(sql)

    def _query_orphan_count(self, table1: str, schema1: str, full_table1: str, quoted_col1: str,
                             table2: str, schema2: str, full_table2: str, quoted_col2: str) -> pd.DataFrame:
        """Query orphan count (rows in A with no match in B) with sampling."""
        sample1 = self._get_sample_clause(table1, schema1)
        sample2 = self._get_sample_clause(table2, schema2)

        # Create CTEs for sampled tables to avoid referencing same sample multiple times
        ctes = []
        table1_ref = full_table1
        table2_ref = full_table2

        if sample1:
            ctes.append(f"sampled_table1 AS (SELECT * FROM {full_table1}{sample1})")
            table1_ref = "sampled_table1"

        if sample2:
            ctes.append(f"sampled_table2 AS (SELECT * FROM {full_table2}{sample2})")
            table2_ref = "sampled_table2"

        cte_clause = "WITH " + ",\n".join(ctes) + ",\n" if ctes else "WITH "

        sql = f"""
        {cte_clause}orphans AS (
          SELECT COUNT(*) AS orphan_count
          FROM {table1_ref} A
          LEFT JOIN {table2_ref} B
            ON A.{quoted_col1} = B.{quoted_col2}
          WHERE B.{quoted_col2} IS NULL
            AND A.{quoted_col1} IS NOT NULL
        ),
        total_rows AS (
          SELECT COUNT(*) AS rows_a
          FROM {table1_ref}
          WHERE {quoted_col1} IS NOT NULL
        )
        SELECT
          orphans.orphan_count,
          SAFE_DIVIDE(orphans.orphan_count, total_rows.rows_a) AS orphan_rate,
          total_rows.rows_a
        FROM orphans, total_rows
        """
        return self.db.query(sql)

    def _query_uniqueness(self, table: str, schema: str, full_table: str, quoted_col: str) -> pd.DataFrame:
        """Query uniqueness check with sampling."""
        sample = self._get_sample_clause(table, schema)

        # Create CTE for sampled table if needed
        if sample:
            sql = f"""
            WITH sampled_table AS (SELECT * FROM {full_table}{sample})
            SELECT
              COUNT(*) AS row_count,
              COUNT(DISTINCT {quoted_col}) AS distinct_count,
              COUNT(*) = COUNT(DISTINCT {quoted_col}) AS is_unique
            FROM sampled_table
            WHERE {quoted_col} IS NOT NULL
            """
        else:
            sql = f"""
            SELECT
              COUNT(*) AS row_count,
              COUNT(DISTINCT {quoted_col}) AS distinct_count,
              COUNT(*) = COUNT(DISTINCT {quoted_col}) AS is_unique
            FROM {full_table}
            WHERE {quoted_col} IS NOT NULL
            """
        return self.db.query(sql)

    def _query_approximate_distincts(self, full_table1: str, quoted_col1: str, 
                                       full_table2: str, quoted_col2: str) -> pd.DataFrame:
        """Query approximate distinct counts using database adapter."""
        try:
            # Use adapter's approx_count_distinct method for database portability
            # Extract table/column names from full references
            table1_parts = full_table1.split('.')
            table2_parts = full_table2.split('.')
            table1 = table1_parts[-1]
            table2 = table2_parts[-1]
            schema1 = table1_parts[-2] if len(table1_parts) > 2 else None
            schema2 = table2_parts[-2] if len(table2_parts) > 2 else None
            col1 = quoted_col1.strip('`[]"')
            col2 = quoted_col2.strip('`[]"')
            
            distinct_a = self.db.approx_count_distinct(table1, col1, schema1)
            distinct_b = self.db.approx_count_distinct(table2, col2, schema2)
            
            return pd.DataFrame([{
                'distinct_a': distinct_a,
                'distinct_b': distinct_b
            }])
            
        except Exception as e:
            logger.warning(f"Adapter approx_count_distinct failed, falling back to SQL: {e}")
            # Fallback to SQL for databases that support APPROX_COUNT_DISTINCT directly
            sql = f"""
            SELECT 
              (SELECT APPROX_COUNT_DISTINCT({quoted_col1}) 
               FROM {full_table1} 
               WHERE {quoted_col1} IS NOT NULL) AS distinct_a,
              (SELECT APPROX_COUNT_DISTINCT({quoted_col2}) 
               FROM {full_table2} 
               WHERE {quoted_col2} IS NOT NULL) AS distinct_b
            """
            return self.db.query(sql)

    def _query_overlap_sampled(self, full_table1: str, quoted_col1: str,
                               full_table2: str, quoted_col2: str, 
                               sample_size: int = 1000) -> pd.DataFrame:
        """
        Database-agnostic overlap detection using application-level sampling.
        
        This approach works across all databases by:
        1. Sampling distinct values via adapter's sample_distinct method if available
        2. Testing for membership using IN clauses (portable SQL)
        3. Fallback to LIMIT-based sampling for databases without specific sampling
        """
        try:
            # Try to use database adapter for sampling if available
            if hasattr(self.db, 'sample_distinct'):
                # Extract table/column names from full references
                table1_parts = full_table1.split('.')
                col1 = quoted_col1.strip('`[]"')
                table1 = table1_parts[-1]
                schema1 = table1_parts[-2] if len(table1_parts) > 2 else None
                
                sample_df = self.db.sample_distinct(table1, col1, sample_size, schema1)
            else:
                # Fallback to simple LIMIT-based sampling
                sample_sql = f"""
                SELECT DISTINCT {quoted_col1} 
                FROM {full_table1} 
                WHERE {quoted_col1} IS NOT NULL
                LIMIT {sample_size}
                """
                sample_df = self.db.query(sample_sql)
                
            if sample_df.empty:
                return pd.DataFrame([{
                    'overlap_distinct': 0,
                    'cov_a_in_b': 0.0,
                    'cov_b_in_a': 0.0
                }])
            
            # Convert sample values to a string for the IN clause
            sample_values = sample_df.iloc[:, 0].dropna().tolist()
            if not sample_values:
                return pd.DataFrame([{
                    'overlap_distinct': 0,
                    'cov_a_in_b': 0.0,
                    'cov_b_in_a': 0.0
                }])
            
            # Create a safe IN clause by properly quoting values (database-agnostic)
            values_str = self._build_in_clause_string(sample_values, sample_df)
            if not values_str:
                return pd.DataFrame([{
                    'overlap_distinct': 0,
                    'cov_a_in_b': 0.0,
                    'cov_b_in_a': 0.0
                }])
            
            # Test how many sample values exist in table2 using portable SQL
            overlap_sql = f"""
            SELECT COUNT(DISTINCT {quoted_col1}) AS overlap_count
            FROM (
                SELECT {quoted_col1} 
                FROM {full_table1} 
                WHERE {quoted_col1} IS NOT NULL
                AND {quoted_col1} IN ({values_str})
            ) sampled_values
            WHERE {quoted_col1} IN (
                SELECT DISTINCT {quoted_col2} 
                FROM {full_table2} 
                WHERE {quoted_col2} IS NOT NULL
            )
            """
            
            overlap_df = self.db.query(overlap_sql)
            overlap_count = int(overlap_df.iloc[0]['overlap_count']) if not overlap_df.empty else 0
            
            # Get distinct counts for coverage calculation (use appropriate method)
            if hasattr(self.db, 'supports_approximate_functions') and self.db.supports_approximate_functions():
                distinct_df = self._query_approximate_distincts(full_table1, quoted_col1, full_table2, quoted_col2)
            else:
                distinct_df = self._query_exact_distincts(full_table1, quoted_col1, full_table2, quoted_col2)
                
            if distinct_df.empty:
                return pd.DataFrame([{
                    'overlap_distinct': overlap_count,
                    'cov_a_in_b': 0.0,
                    'cov_b_in_a': 0.0
                }])
                
            distinct_a = int(distinct_df.iloc[0]['distinct_a'])
            distinct_b = int(distinct_df.iloc[0]['distinct_b'])
            
            # Calculate coverage (approximate, since we used sampling)
            sample_ratio = sample_size / distinct_a if distinct_a > 0 else 0
            estimated_overlap = overlap_count / sample_ratio if sample_ratio > 0 else 0
            
            cov_a_in_b = estimated_overlap / distinct_a if distinct_a > 0 else 0
            cov_b_in_a = estimated_overlap / distinct_b if distinct_b > 0 else 0
            
            return pd.DataFrame([{
                'overlap_distinct': overlap_count,
                'cov_a_in_b': min(cov_a_in_b, 1.0),
                'cov_b_in_a': min(cov_b_in_a, 1.0)
            }])
            
        except Exception as e:
            logger.error(f"Overlap sampling failed: {e}")
            return pd.DataFrame([{
                'overlap_distinct': 0,
                'cov_a_in_b': 0.0,
                'cov_b_in_a': 0.0
            }])

    def _build_in_clause_string(self, sample_values: list, sample_df: pd.DataFrame) -> str:
        """
        Build a portable IN clause string for different data types.
        
        This method creates properly quoted IN clause values that work across
        different SQL databases while handling data type differences.
        """
        try:
            if pd.api.types.is_numeric_dtype(sample_df.iloc[:, 0]):
                # Numeric values - no quoting needed (works across all databases)
                return ','.join(str(int(v)) if pd.notnull(v) else 'NULL' for v in sample_values)
            else:
                # String values - need proper quoting and escaping
                quoted_values = []
                for v in sample_values:
                    if pd.isnull(v):
                        continue
                    # Escape single quotes by doubling them (standard SQL)
                    escaped = str(v).replace("'", "''")
                    quoted_values.append(f"'{escaped}'")
                return ','.join(quoted_values)
        except Exception as e:
            logger.warning(f"Failed to build IN clause: {e}")
            return ""

    def _query_exact_distincts(self, full_table1: str, quoted_col1: str, 
                                full_table2: str, quoted_col2: str) -> pd.DataFrame:
        """Query exact distinct counts when approximate functions aren't available."""
        sql = f"""
        SELECT 
          (SELECT COUNT(DISTINCT {quoted_col1}) 
           FROM {full_table1} 
           WHERE {quoted_col1} IS NOT NULL) AS distinct_a,
          (SELECT COUNT(DISTINCT {quoted_col2}) 
           FROM {full_table2} 
           WHERE {quoted_col2} IS NOT NULL) AS distinct_b
        """
        return self.db.query(sql)

    def _query_approximate_uniqueness(self, full_table: str, quoted_col: str) -> pd.DataFrame:
        """Query uniqueness using database adapter for portability."""
        try:
            if hasattr(self.db, 'supports_approximate_functions') and self.db.supports_approximate_functions():
                # Use adapter for database-agnostic approach with approximation
                table_parts = full_table.split('.')
                table = table_parts[-1]
                schema = table_parts[-2] if len(table_parts) > 2 else None
                col = quoted_col.strip('`[]"')
                
                # Get approximate distinct count and total rows
                approx_distinct = self.db.approx_count_distinct(table, col, schema)
                
                # Get row count via simple query
                row_count_sql = f"""
                SELECT COUNT(*) as row_count 
                FROM {full_table} 
                WHERE {quoted_col} IS NOT NULL
                """
                row_count_df = self.db.query(row_count_sql)
                row_count = int(row_count_df.iloc[0]['row_count']) if not row_count_df.empty else 0
                
                # Determine uniqueness (allowing 1% tolerance for approximation)
                is_unique = approx_distinct >= (0.99 * row_count) if row_count > 0 else False
                
                return pd.DataFrame([{'is_unique': is_unique}])
            else:
                # Fallback to exact uniqueness check
                sql = f"""
                SELECT 
                  CASE 
                    WHEN COUNT(DISTINCT {quoted_col}) <= 1.01 * COUNT(*) 
                    THEN true 
                    ELSE false 
                  END AS is_unique
                FROM {full_table} 
                WHERE {quoted_col} IS NOT NULL
                """
                return self.db.query(sql)
            
        except Exception as e:
            logger.warning(f"Uniqueness check failed, using SQL fallback: {e}")
            # Final fallback to SQL approach
            sql = f"""
            SELECT 
              CASE 
                WHEN COUNT(DISTINCT {quoted_col}) <= 1.01 * COUNT(*) 
                THEN true 
                ELSE false 
              END AS is_unique
            FROM {full_table} 
            WHERE {quoted_col} IS NOT NULL
            """
            return self.db.query(sql)

    def _query_null_rate(self, table: str, schema: str, full_table: str, quoted_col: str) -> pd.DataFrame:
        """Query null rate with sampling."""
        sample = self._get_sample_clause(table, schema)

        # Create CTE for sampled table if needed
        if sample:
            sql = f"""
            WITH sampled_table AS (SELECT * FROM {full_table}{sample})
            SELECT
              SUM(CASE WHEN {quoted_col} IS NULL THEN 1 ELSE 0 END) AS null_count,
              COUNT(*) AS total_count,
              SAFE_DIVIDE(
                SUM(CASE WHEN {quoted_col} IS NULL THEN 1 ELSE 0 END),
                COUNT(*)
              ) AS null_rate
            FROM sampled_table
            """
        else:
            sql = f"""
            SELECT
              SUM(CASE WHEN {quoted_col} IS NULL THEN 1 ELSE 0 END) AS null_count,
              COUNT(*) AS total_count,
              SAFE_DIVIDE(
                SUM(CASE WHEN {quoted_col} IS NULL THEN 1 ELSE 0 END),
                COUNT(*)
              ) AS null_rate
            FROM {full_table}
            """
        return self.db.query(sql)
