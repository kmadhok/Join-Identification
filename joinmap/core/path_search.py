"""
Multi-hop join path search and scoring.

This module enumerates and scores simple paths between tables in the join graph,
enabling discovery of multi-hop join sequences.
"""

import logging
from pathlib import Path
from typing import Dict, List, Tuple

import networkx as nx
import pandas as pd
from tqdm import tqdm

logger = logging.getLogger(__name__)


class PathSearchEngine:
    """
    Searches for multi-hop join paths in the table graph.

    Enumerates simple paths up to max_hops length and scores them based on:
    - Bottleneck edge score (weakest link)
    - Shape penalties (M:N paths are penalized)
    - Length penalties (longer paths are penalized)
    """

    def __init__(self, config: Dict, output_dir: str):
        """
        Initialize the path search engine.

        Args:
            config: Configuration dictionary with graph settings
            output_dir: Output directory for results
        """
        self.config = config
        self.output_dir = output_dir

        self.max_hops = config.get("graph", {}).get("max_hops", 4)
        self.alpha_len_penalty = config.get("graph", {}).get("alpha_len_penalty", 0.92)
        self.shape_penalties = config.get("graph", {}).get("shape_penalties", {
            "1:1": 1.00,
            "M:1": 0.95,
            "1:M": 0.95,
            "M:N": 0.75
        })

    def run(self, G: nx.Graph) -> pd.DataFrame:
        """
        Enumerate and score all paths in the graph.

        Args:
            G: Table graph from graph builder

        Returns:
            DataFrame with all paths and scores
        """
        logger.info(f"Searching for paths up to {self.max_hops} hops...")

        all_paths = []
        nodes = list(G.nodes())

        # Enumerate paths between all pairs
        for i, start_table in enumerate(tqdm(nodes, desc="Finding paths")):
            for end_table in nodes[i+1:]:  # Avoid duplicates
                if start_table == end_table:
                    continue

                # Find all simple paths up to max_hops
                try:
                    paths = nx.all_simple_paths(
                        G,
                        start_table,
                        end_table,
                        cutoff=self.max_hops
                    )

                    for path in paths:
                        path_info = self._analyze_path(G, path)
                        if path_info:
                            all_paths.append(path_info)

                except nx.NetworkXNoPath:
                    # No path exists
                    continue
                except Exception as e:
                    logger.warning(f"Error finding paths from {start_table} to {end_table}: {e}")

        # Convert to DataFrame and sort by score
        paths_df = pd.DataFrame(all_paths)

        if not paths_df.empty:
            paths_df = paths_df.sort_values("path_score", ascending=False)

        # Save to CSV
        output_path = Path(self.output_dir) / "join_paths.csv"
        paths_df.to_csv(output_path, index=False)

        logger.info(f"Found {len(paths_df)} paths, saved to {output_path}")

        return paths_df

    def _analyze_path(self, G: nx.Graph, path: List[str]) -> Dict:
        """
        Analyze and score a single path.

        Args:
            G: Graph
            path: List of table names in the path

        Returns:
            Dictionary with path information and score
        """
        if len(path) < 2:
            return None

        # Extract edge information
        edges = []
        edge_scores = []
        shapes = []
        columns = []

        for i in range(len(path) - 1):
            u, v = path[i], path[i+1]
            edge_data = G[u][v]

            edges.append((u, v))
            edge_scores.append(edge_data.get('edge_score', 0.0))
            shapes.append(edge_data.get('shape', 'unknown'))
            columns.append(f"{edge_data.get('column1', '?')}↔{edge_data.get('column2', '?')}")

        # Compute path score
        path_score, score_breakdown = self._score_path(edge_scores, shapes)

        # Find bottleneck (weakest edge)
        bottleneck_idx = edge_scores.index(min(edge_scores))
        bottleneck_table_pair = f"{edges[bottleneck_idx][0]} ↔ {edges[bottleneck_idx][1]}"
        bottleneck_edge_score = edge_scores[bottleneck_idx]

        # Detect flags
        has_mn = "M:N" in shapes
        has_date = any("date" in str(col).lower() for col in columns)
        has_composite = False  # Would require composite key checker

        # Build result
        return {
            "start_table": path[0],
            "end_table": path[-1],
            "hops": len(path) - 1,
            "path_tables": " → ".join(path),
            "path_cols": " → ".join(columns),
            "path_shapes": " → ".join(shapes),
            "bottleneck_table_pair": bottleneck_table_pair,
            "bottleneck_edge_score": round(bottleneck_edge_score, 4),
            "min_edge_score": round(min(edge_scores), 4),
            "avg_edge_score": round(sum(edge_scores) / len(edge_scores), 4),
            "has_mn": has_mn,
            "has_date": has_date,
            "has_composite": has_composite,
            "path_score": round(path_score, 4),
            "notes": self._generate_notes(shapes, has_mn, bottleneck_edge_score)
        }

    def _score_path(self, edge_scores: List[float], shapes: List[str]) -> Tuple[float, Dict]:
        """
        Score a path using the canonical formula.

        Args:
            edge_scores: List of edge scores along the path
            shapes: List of shapes along the path

        Returns:
            Tuple of (path_score, breakdown_dict)
        """
        # Bottleneck score (minimum edge score)
        score_edges = min(edge_scores) if edge_scores else 0.0

        # Shape penalty (product of individual shape penalties)
        shape_pen = 1.0
        for shape in shapes:
            shape_pen *= self.shape_penalties.get(shape, 0.75)

        # Length penalty
        num_hops = len(edge_scores)
        len_pen = self.alpha_len_penalty ** num_hops

        # Final score
        path_score = score_edges * shape_pen * len_pen

        breakdown = {
            "bottleneck_score": score_edges,
            "shape_penalty": shape_pen,
            "length_penalty": len_pen
        }

        return path_score, breakdown

    def _generate_notes(self, shapes: List[str], has_mn: bool, bottleneck_score: float) -> str:
        """Generate human-readable notes about the path."""
        notes = []

        if has_mn:
            notes.append("Contains M:N join (may produce duplicates)")

        if bottleneck_score < 0.7:
            notes.append(f"Weak bottleneck (score={bottleneck_score:.2f})")

        if len(shapes) >= 3:
            notes.append(f"Long path ({len(shapes)} hops)")

        return "; ".join(notes) if notes else "Clean path"
