"""
Edge scorer and shape classifier.

This module applies the canonical scoring formula to edges and classifies
join shapes (M:1, 1:1, M:N) based on uniqueness properties.
"""

import logging
from pathlib import Path
from typing import Dict

import pandas as pd

logger = logging.getLogger(__name__)


class EdgeScorer:
    """
    Scores edges and classifies join shapes.

    Implements the canonical scoring formula from the PRD:
    - Weighted sum of coverage, match ratios, uniqueness, name similarity
    - Penalties for orphans, nulls, and M:N relationships
    - Boosts for date dimensions
    """

    def __init__(self, config: Dict, output_dir: str):
        """
        Initialize the edge scorer.

        Args:
            config: Configuration dictionary with scorer weights
            output_dir: Output directory for results
        """
        self.config = config
        self.output_dir = output_dir

        # Get weights from config (with defaults from PRD)
        scorer_config = config.get("scorer", {})
        self.weight_cov_a_in_b = scorer_config.get("weight_cov_a_in_b", 0.35)
        self.weight_cov_b_in_a = scorer_config.get("weight_cov_b_in_a", 0.15)
        self.weight_match_ratio_a = scorer_config.get("weight_match_ratio_a", 0.15)
        self.weight_match_ratio_b = scorer_config.get("weight_match_ratio_b", 0.05)
        self.weight_uniq_b = scorer_config.get("weight_uniq_b", 0.15)
        self.weight_name_score = scorer_config.get("weight_name_score", 0.10)
        self.penalty_orphan_rate = scorer_config.get("penalty_orphan_rate", 0.10)
        self.penalty_null = scorer_config.get("penalty_null", 0.05)
        self.penalty_mn = scorer_config.get("penalty_mn", 0.10)
        self.boost_date_dim = scorer_config.get("boost_date_dim", 0.03)

        self.min_edge_score = config.get("metrics", {}).get("min_edge_score", 0.65)

    def run(self, edges_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
        """
        Score all edges and generate table_edges summary.

        Args:
            edges_df: DataFrame from edge metrics engine

        Returns:
            Tuple of (scored_column_edges, table_edges)
        """
        logger.info(f"Scoring {len(edges_df)} edges...")

        # Score and classify each edge
        scored_edges = []
        for _, row in edges_df.iterrows():
            scored_edge = self._score_edge(row)
            scored_edges.append(scored_edge)

        scored_df = pd.DataFrame(scored_edges)

        # Filter by minimum score
        before_count = len(scored_df)
        scored_df = scored_df[scored_df["edge_score"] >= self.min_edge_score]
        logger.info(
            f"Kept {len(scored_df)}/{before_count} edges with score >= {self.min_edge_score}"
        )

        # Generate table_edges (best edge per table pair)
        table_edges_df = self._generate_table_edges(scored_df)

        # Save both outputs
        column_edges_path = Path(self.output_dir) / "column_edges_scored.csv"
        scored_df.to_csv(column_edges_path, index=False)
        logger.info(f"Saved scored column edges to {column_edges_path}")

        table_edges_path = Path(self.output_dir) / "table_edges.csv"
        table_edges_df.to_csv(table_edges_path, index=False)
        logger.info(f"Saved table edges to {table_edges_path}")

        return scored_df, table_edges_df

    def _score_edge(self, row: pd.Series) -> Dict:
        """
        Score a single edge and classify its shape.

        Args:
            row: Row from edges DataFrame

        Returns:
            Dictionary with all original metrics plus shape and edge_score
        """
        # Extract metrics (with defaults for missing values)
        cov_a_in_b = row.get("coverage_a_in_b", 0.0)
        cov_b_in_a = row.get("coverage_b_in_a", 0.0)
        match_ratio_a = row.get("match_ratio_a", 0.0)
        match_ratio_b = row.get("match_ratio_b", 0.0)
        uniq_a = row.get("uniq_a", False)
        uniq_b = row.get("uniq_b", False)
        name_score = row.get("name_score", 0.0)
        orphan_rate_a = row.get("orphan_rate_a", 0.0)
        null_rate_a = row.get("null_rate_a", 0.0)
        null_rate_b = row.get("null_rate_b", 0.0)

        # Classify shape
        shape = self._classify_shape(uniq_a, uniq_b)

        # Detect date dimension
        is_date_dim = self._is_date_dimension(row.get("column1", ""), row.get("column2", ""))

        # Compute null penalty
        avg_null_rate = (null_rate_a + null_rate_b) / 2.0
        null_penalty = avg_null_rate * self.penalty_null

        # Canonical scoring formula (from PRD)
        edge_score = (
            self.weight_cov_a_in_b * cov_a_in_b +
            self.weight_cov_b_in_a * cov_b_in_a +
            self.weight_match_ratio_a * match_ratio_a +
            self.weight_match_ratio_b * match_ratio_b +
            self.weight_uniq_b * (1.0 if uniq_b else 0.0) +
            self.weight_name_score * name_score -
            self.penalty_orphan_rate * orphan_rate_a -
            null_penalty
        )

        # Apply shape penalty
        if shape == "M:N":
            edge_score -= self.penalty_mn

        # Apply date dimension boost
        if is_date_dim:
            edge_score += self.boost_date_dim

        # Clamp to [0, 1]
        edge_score = max(0.0, min(1.0, edge_score))

        # Build result dict with all original columns plus new ones
        result = row.to_dict()
        result.update({
            "shape": shape,
            "is_date_dim": is_date_dim,
            "edge_score": round(edge_score, 4)
        })

        return result

    def _classify_shape(self, uniq_a: bool, uniq_b: bool) -> str:
        """
        Classify join shape based on uniqueness.

        Args:
            uniq_a: Is column A unique?
            uniq_b: Is column B unique?

        Returns:
            Shape string: "1:1", "M:1", "1:M", or "M:N"
        """
        if uniq_a and uniq_b:
            return "1:1"
        elif uniq_b and not uniq_a:
            return "M:1"  # A → B is many-to-one (FK → PK)
        elif uniq_a and not uniq_b:
            return "1:M"  # A → B is one-to-many
        else:
            return "M:N"  # Many-to-many

    def _is_date_dimension(self, col1: str, col2: str) -> bool:
        """
        Check if either column appears to be a date dimension.

        Args:
            col1: First column name
            col2: Second column name

        Returns:
            True if looks like a date dimension join
        """
        date_patterns = ["date", "time", "timestamp", "datetime", "day", "month", "year"]

        col1_lower = col1.lower()
        col2_lower = col2.lower()

        return any(pattern in col1_lower or pattern in col2_lower for pattern in date_patterns)

    def _generate_table_edges(self, scored_df: pd.DataFrame) -> pd.DataFrame:
        """
        Generate table_edges by selecting best edge per table pair.

        Args:
            scored_df: Scored column edges DataFrame

        Returns:
            DataFrame with best edge per table pair
        """
        table_edges = []

        # Group by table pair
        for (schema1, table1, schema2, table2), group in scored_df.groupby(
            ["schema1", "table1", "schema2", "table2"]
        ):
            # Sort by edge_score descending
            group_sorted = group.sort_values("edge_score", ascending=False)

            # Get best edge
            best = group_sorted.iloc[0]

            # Count supporting columns (edges with score >= 0.7)
            num_supporting = len(group_sorted[group_sorted["edge_score"] >= 0.7])

            # Build evidence refs (list of column pairs)
            evidence_refs = []
            for _, row in group_sorted.head(5).iterrows():  # Top 5
                evidence_refs.append(f"{row['column1']}↔{row['column2']}({row['edge_score']:.2f})")

            table_edges.append({
                "schema1": schema1,
                "table1": table1,
                "schema2": schema2,
                "table2": table2,
                "best_column1": best["column1"],
                "best_column2": best["column2"],
                "shape": best["shape"],
                "edge_score": best["edge_score"],
                "coverage_a_in_b": best["coverage_a_in_b"],
                "orphan_rate_a": best["orphan_rate_a"],
                "num_supporting_cols": num_supporting,
                "evidence_refs": "; ".join(evidence_refs)
            })

        return pd.DataFrame(table_edges)
