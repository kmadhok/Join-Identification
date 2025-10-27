"""
Candidate blocker for join discovery.

This module generates candidate column pairs for join discovery using type blocking,
name blocking, and optional sketch blocking (MinHash/LSH).
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pandas as pd
from tqdm import tqdm

from joinmap.adapters.base import DBAdapter
from joinmap.core.name_normalizer import NameNormalizer
from joinmap.core.sketcher import ColumnSketcher

logger = logging.getLogger(__name__)


class CandidateBlocker:
    """
    Generates candidate column pairs for join discovery.

    Uses multiple blocking strategies:
    1. Type blocking: Only compare columns with compatible types
    2. Name blocking: Use normalized names and LLM synonym clusters
    3. Sketch blocking (optional): Use MinHash/LSH for large schemas
    """

    # Type compatibility mapping
    TYPE_COMPAT = {
        "INT64": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING"},
        "INTEGER": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING"},
        "FLOAT64": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING"},
        "NUMERIC": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING"},
        "BIGNUMERIC": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING"},
        "STRING": {"INT64", "INTEGER", "FLOAT64", "NUMERIC", "BIGNUMERIC", "STRING", "BYTES"},
        "BYTES": {"STRING", "BYTES"},
        "DATE": {"DATE", "DATETIME", "TIMESTAMP", "STRING"},
        "DATETIME": {"DATE", "DATETIME", "TIMESTAMP", "STRING"},
        "TIMESTAMP": {"DATE", "DATETIME", "TIMESTAMP", "STRING"},
        "TIME": {"TIME", "STRING"},
    }

    def __init__(self, db: DBAdapter, config: Dict, output_dir: str):
        """
        Initialize the candidate blocker.

        Args:
            db: Database adapter
            config: Configuration dictionary
            output_dir: Output directory for results
        """
        self.db = db
        self.config = config
        self.output_dir = output_dir

        self.use_name_block = config.get("blocking", {}).get("use_name_block", True)
        self.use_sketch_block = config.get("blocking", {}).get("use_sketch_block", True)

        self.name_normalizer = NameNormalizer(config, output_dir)
        self.sketcher: Optional[ColumnSketcher] = None

    def run(self, profile_df: pd.DataFrame) -> pd.DataFrame:
        """
        Generate candidate pairs from column profiles.

        Args:
            profile_df: DataFrame from profiler with column information

        Returns:
            DataFrame with candidate pairs
        """
        logger.info("Generating candidate column pairs...")

        # Optionally use LLM for synonym clustering
        if self.use_name_block and self.name_normalizer.llm_enabled:
            all_columns = profile_df["column"].unique().tolist()
            self.name_normalizer.propose_synonym_clusters(all_columns)

        # Optionally build sketch index
        if self.use_sketch_block and len(profile_df) > 100:
            logger.info("Building MinHash/LSH index for sketch blocking...")
            self.sketcher = ColumnSketcher(self.db, self.config)
            self.sketcher.sketch_columns(profile_df)
            self.sketcher.build_lsh_index()

        # Generate pairs
        candidates = self._generate_candidates(profile_df)

        # Convert to DataFrame
        candidate_df = pd.DataFrame(candidates, columns=[
            "table1", "schema1", "column1", "dtype1",
            "table2", "schema2", "column2", "dtype2",
            "block_type", "name_score"
        ])

        # Save to CSV
        output_path = Path(self.output_dir) / "candidate_pairs.csv"
        candidate_df.to_csv(output_path, index=False)
        logger.info(f"Generated {len(candidate_df)} candidate pairs, saved to {output_path}")

        return candidate_df

    def _generate_candidates(self, profile_df: pd.DataFrame) -> List[Tuple]:
        """Generate candidate pairs using blocking strategies."""
        candidates = []
        seen_pairs = set()

        # Convert profile to list for easier iteration
        profiles = profile_df.to_dict("records")

        logger.info("Applying blocking strategies...")

        for i, prof1 in enumerate(tqdm(profiles, desc="Blocking pairs")):
            for j, prof2 in enumerate(profiles):
                if i >= j:
                    continue  # Avoid duplicates and self-pairs

                # Skip same table
                if prof1["table"] == prof2["table"] and prof1["schema"] == prof2["schema"]:
                    continue

                # Create ordered pair key
                pair_key = self._make_pair_key(
                    prof1["schema"], prof1["table"], prof1["column"],
                    prof2["schema"], prof2["table"], prof2["column"]
                )

                if pair_key in seen_pairs:
                    continue

                # Type blocking
                if not self._types_compatible(prof1["data_type"], prof2["data_type"]):
                    continue

                # Name blocking
                name_score = 0.0
                block_type = "type"

                if self.use_name_block:
                    name_score = self.name_normalizer.compute_similarity(
                        prof1["column"], prof2["column"]
                    )

                    # Check if they're synonyms
                    if self.name_normalizer.are_synonyms(prof1["column"], prof2["column"]):
                        block_type = "name+llm"
                        name_score = max(name_score, 0.9)  # Boost LLM matches
                    elif name_score >= 0.5:  # Threshold for name similarity
                        block_type = "name"

                # Sketch blocking (if name blocking didn't match and sketch is enabled)
                if block_type == "type" and self.sketcher:
                    # Check if LSH found this pair
                    table1 = f"{prof1['schema']}.{prof1['table']}"
                    table2 = f"{prof2['schema']}.{prof2['table']}"

                    similar_cols = self.sketcher.query_similar(table1, prof1["column"])
                    for sim_table, sim_col, jaccard in similar_cols:
                        if sim_table == table2 and sim_col == prof2["column"]:
                            if jaccard >= self.config.get("blocking", {}).get("minhash", {}).get("lsh_threshold", 0.3):
                                block_type = "sketch"
                                break

                # Only keep pairs that passed some blocking criterion beyond just type
                if block_type != "type" or name_score >= 0.3:
                    candidates.append((
                        prof1["table"], prof1["schema"], prof1["column"], prof1["data_type"],
                        prof2["table"], prof2["schema"], prof2["column"], prof2["data_type"],
                        block_type, round(name_score, 4)
                    ))
                    seen_pairs.add(pair_key)

        return candidates

    def _types_compatible(self, type1: str, type2: str) -> bool:
        """Check if two types are compatible for joins."""
        # Normalize types
        norm1 = type1.split("(")[0].upper()
        norm2 = type2.split("(")[0].upper()

        # Check compatibility
        if norm1 in self.TYPE_COMPAT:
            return norm2 in self.TYPE_COMPAT[norm1]

        # Fallback: exact match
        return norm1 == norm2

    def _make_pair_key(
        self,
        schema1: str, table1: str, col1: str,
        schema2: str, table2: str, col2: str
    ) -> Tuple:
        """Create ordered pair key to avoid duplicates."""
        id1 = (schema1, table1, col1)
        id2 = (schema2, table2, col2)

        if id1 < id2:
            return (id1, id2)
        else:
            return (id2, id1)
