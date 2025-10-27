"""
MinHash/LSH sketcher for efficient column similarity estimation.

This module uses MinHash signatures and Locality-Sensitive Hashing (LSH) to quickly
identify column pairs with potential overlap, useful for large schemas.
"""

import logging
from typing import Dict, List, Set, Tuple

import pandas as pd
from datasketch import MinHash, MinHashLSH

from joinmap.adapters.base import DBAdapter

logger = logging.getLogger(__name__)


class ColumnSketcher:
    """
    Creates MinHash sketches of columns for efficient similarity estimation.

    Uses LSH to quickly find candidate pairs with estimated Jaccard similarity
    above a threshold.
    """

    def __init__(self, db: DBAdapter, config: Dict):
        """
        Initialize the column sketcher.

        Args:
            db: Database adapter
            config: Configuration dict with sketching settings
        """
        self.db = db
        self.config = config
        self.num_perm = config.get("blocking", {}).get("minhash", {}).get("num_hashes", 64)
        self.sample_size = config.get("blocking", {}).get("minhash", {}).get("sample_distinct", 20000)
        self.lsh_threshold = config.get("blocking", {}).get("minhash", {}).get("lsh_threshold", 0.3)

        # MinHash signatures for each column
        self.signatures: Dict[Tuple[str, str], MinHash] = {}

        # LSH index
        self.lsh: Optional[MinHashLSH] = None

    def sketch_columns(self, profile_df: pd.DataFrame) -> None:
        """
        Create MinHash sketches for all columns in the profile.

        Args:
            profile_df: DataFrame from profiler with column information
        """
        logger.info(f"Creating MinHash sketches for {len(profile_df)} columns...")

        for _, row in profile_df.iterrows():
            table = row["table"]
            schema = row["schema"]
            column = row["column"]

            try:
                # Sample distinct values
                sample_df = self.db.sample_distinct(
                    table=table,
                    column=column,
                    k=self.sample_size,
                    schema=schema
                )

                # Create MinHash signature
                minhash = MinHash(num_perm=self.num_perm)
                for value in sample_df[column]:
                    if value is not None:
                        # Convert to string and add to MinHash
                        minhash.update(str(value).encode("utf-8"))

                # Store signature
                key = (f"{schema}.{table}", column)
                self.signatures[key] = minhash

                logger.debug(f"Sketched {key}: {len(sample_df)} distinct values")

            except Exception as e:
                logger.warning(f"Failed to sketch {schema}.{table}.{column}: {e}")

        logger.info(f"Created {len(self.signatures)} MinHash sketches")

    def build_lsh_index(self) -> None:
        """Build LSH index from MinHash signatures."""
        if not self.signatures:
            logger.warning("No signatures to index")
            return

        logger.info("Building LSH index...")

        self.lsh = MinHashLSH(
            threshold=self.lsh_threshold,
            num_perm=self.num_perm
        )

        for key, minhash in self.signatures.items():
            # Use table.column as key
            lsh_key = f"{key[0]}.{key[1]}"
            self.lsh.insert(lsh_key, minhash)

        logger.info(f"Built LSH index with {len(self.signatures)} signatures")

    def query_similar(self, table: str, column: str) -> List[Tuple[str, str, float]]:
        """
        Query LSH index for columns similar to the given column.

        Args:
            table: Fully qualified table name (schema.table)
            column: Column name

        Returns:
            List of (table, column, estimated_jaccard) tuples
        """
        if not self.lsh:
            logger.warning("LSH index not built")
            return []

        key = (table, column)
        if key not in self.signatures:
            logger.warning(f"No signature for {table}.{column}")
            return []

        minhash = self.signatures[key]
        query_key = f"{table}.{column}"

        # Query LSH
        result_keys = self.lsh.query(minhash)

        results = []
        for result_key in result_keys:
            if result_key == query_key:
                continue  # Skip self

            # Parse result key
            parts = result_key.rsplit(".", 1)
            if len(parts) != 2:
                continue
            result_table, result_column = parts

            # Estimate Jaccard similarity
            result_sig = self.signatures.get((result_table, result_column))
            if result_sig:
                jaccard = minhash.jaccard(result_sig)
                results.append((result_table, result_column, jaccard))

        return sorted(results, key=lambda x: x[2], reverse=True)

    def get_all_candidate_pairs(self) -> Set[Tuple[str, str, str, str]]:
        """
        Get all candidate pairs from LSH index.

        Returns:
            Set of (table1, column1, table2, column2) tuples
        """
        if not self.lsh:
            logger.warning("LSH index not built")
            return set()

        pairs = set()
        for (table1, col1), minhash1 in self.signatures.items():
            similar_cols = self.query_similar(table1, col1)
            for table2, col2, jaccard in similar_cols:
                # Create ordered pair to avoid duplicates
                if (table1, col1) < (table2, col2):
                    pairs.add((table1, col1, table2, col2))
                else:
                    pairs.add((table2, col2, table1, col1))

        logger.info(f"LSH found {len(pairs)} candidate pairs")
        return pairs
