"""
Table graph builder for join discovery.

This module builds an undirected graph where nodes are tables and edges are
the best join relationships between table pairs.
"""

import logging
from typing import Dict

import networkx as nx
import pandas as pd

logger = logging.getLogger(__name__)


class TableGraphBuilder:
    """
    Builds a table-level graph from scored column edges.

    Each node is a table, each edge represents the best join between two tables.
    Edges are weighted by edge_score and annotated with join metadata.
    """

    def __init__(self, config: Dict):
        """
        Initialize the graph builder.

        Args:
            config: Configuration dictionary with graph settings
        """
        self.config = config
        self.degree_cap = config.get("graph", {}).get("degree_cap", 10)
        self.min_edge_score = config.get("metrics", {}).get("min_edge_score", 0.65)

    def build_graph(self, table_edges_df: pd.DataFrame) -> nx.Graph:
        """
        Build NetworkX graph from table edges.

        Args:
            table_edges_df: DataFrame with best edge per table pair

        Returns:
            NetworkX undirected graph
        """
        logger.info("Building table graph...")

        G = nx.Graph()

        # Add edges
        for _, row in table_edges_df.iterrows():
            # Create table identifiers
            table_a = f"{row['schema1']}.{row['table1']}"
            table_b = f"{row['schema2']}.{row['table2']}"

            # Only add if meets minimum score
            if row['edge_score'] < self.min_edge_score:
                continue

            # Add edge with all metadata
            G.add_edge(
                table_a,
                table_b,
                edge_score=row['edge_score'],
                shape=row['shape'],
                column1=row['best_column1'],
                column2=row['best_column2'],
                coverage_a_in_b=row['coverage_a_in_b'],
                orphan_rate_a=row['orphan_rate_a'],
                num_supporting_cols=row['num_supporting_cols']
            )

        # Apply degree cap (keep top-K edges per node)
        if self.degree_cap > 0:
            G = self._apply_degree_cap(G)

        logger.info(f"Built graph with {G.number_of_nodes()} nodes and {G.number_of_edges()} edges")

        # Detect bridge tables
        self._detect_bridges(G)

        return G

    def _apply_degree_cap(self, G: nx.Graph) -> nx.Graph:
        """
        Apply degree cap by keeping only top-K edges per node.

        Args:
            G: Input graph

        Returns:
            Graph with degree cap applied
        """
        edges_to_remove = []

        for node in G.nodes():
            # Get all edges for this node
            node_edges = list(G.edges(node, data=True))

            # If degree exceeds cap, remove lowest-scored edges
            if len(node_edges) > self.degree_cap:
                # Sort by edge_score descending
                node_edges_sorted = sorted(
                    node_edges,
                    key=lambda e: e[2].get('edge_score', 0.0),
                    reverse=True
                )

                # Mark excess edges for removal
                for u, v, _ in node_edges_sorted[self.degree_cap:]:
                    edges_to_remove.append((u, v))

        # Remove edges
        G.remove_edges_from(edges_to_remove)

        logger.info(f"Removed {len(edges_to_remove)} edges via degree cap (max {self.degree_cap} per node)")

        return G

    def _detect_bridges(self, G: nx.Graph) -> None:
        """
        Detect and annotate bridge tables (junction tables for M:N relationships).

        A table is a bridge if it has M:1 edges to multiple other tables
        using different key columns.

        Args:
            G: Graph to annotate (modified in place)
        """
        bridges = []

        for node in G.nodes():
            # Get all edges from this node
            edges = list(G.edges(node, data=True))

            # Check if this looks like a bridge/junction table
            # Bridge tables typically have:
            # - Multiple M:1 edges
            # - Different columns used for each edge

            m_to_1_edges = [e for e in edges if e[2].get('shape') == 'M:1']

            if len(m_to_1_edges) >= 2:
                # Check if using different columns
                columns_used = set()
                for u, v, data in m_to_1_edges:
                    col = data.get('column1') if u == node else data.get('column2')
                    columns_used.add(col)

                if len(columns_used) >= 2:
                    bridges.append(node)
                    G.nodes[node]['is_bridge'] = True
                    logger.debug(f"Detected bridge table: {node}")

        if bridges:
            logger.info(f"Detected {len(bridges)} bridge tables")

    def get_graph_summary(self, G: nx.Graph) -> Dict:
        """
        Get summary statistics about the graph.

        Args:
            G: NetworkX graph

        Returns:
            Dictionary with graph statistics
        """
        summary = {
            "num_nodes": G.number_of_nodes(),
            "num_edges": G.number_of_edges(),
            "num_components": nx.number_connected_components(G),
            "avg_degree": sum(dict(G.degree()).values()) / G.number_of_nodes() if G.number_of_nodes() > 0 else 0,
            "num_bridges": sum(1 for n in G.nodes() if G.nodes[n].get('is_bridge', False))
        }

        # Shape distribution
        shapes = [data.get('shape', 'unknown') for _, _, data in G.edges(data=True)]
        summary["shape_distribution"] = pd.Series(shapes).value_counts().to_dict()

        return summary
