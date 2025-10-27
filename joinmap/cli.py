"""
CLI for joinmap - Universal Join Discovery Tool.

This module provides the command-line interface using Typer for orchestrating
the join discovery pipeline across database tables.
"""

import logging
import os
import sys
from pathlib import Path
from typing import Optional

import typer
import yaml
from dotenv import load_dotenv

from joinmap.adapters.bigquery import BigQueryAdapter
from joinmap.core.profiler import ColumnProfiler
from joinmap.core.candidate_blocker import CandidateBlocker
from joinmap.core.overlap_probe import OverlapProbe
from joinmap.core.edge_metrics import EdgeMetricsEngine
from joinmap.core.scorer import EdgeScorer
from joinmap.core.graph_build import TableGraphBuilder
from joinmap.core.path_search import PathSearchEngine
from joinmap.core.reporter import ReportGenerator
from joinmap.data_sources.hybrid.hybrid_pipeline import HybridJoinDiscoveryPipeline

# Load environment variables
load_dotenv()

app = typer.Typer(
    name="joinmap",
    help="Universal Join Discovery & Multi-Hop Path Inference Tool",
    add_completion=False
)


def setup_logging(level: str = "INFO"):
    """Configure logging for the application."""
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )


def load_config(config_path: str) -> dict:
    """Load configuration from YAML file with environment variable substitution."""
    import os
    from pathlib import Path
    
    with open(config_path, "r") as f:
        content = f.read()
    
    # Replace ${VAR_NAME} with environment variable values
    for key, value in os.environ.items():
        content = content.replace(f"${{{key}}}", value)
        content = content.replace(f"${key}", value)  # Also support $VAR_NAME
    
    config = yaml.safe_load(content)

    # Override with environment variables if present
    # GOOGLE_CLOUD_PROJECT is the billing project
    if os.getenv("GOOGLE_CLOUD_PROJECT"):
        config["connection"]["project"] = os.getenv("GOOGLE_CLOUD_PROJECT")

    # BIGQUERY_PROJECT is the project containing the dataset (for cross-project queries)
    # If not set, defaults to the billing project
    if os.getenv("BIGQUERY_PROJECT"):
        config["connection"]["data_project"] = os.getenv("BIGQUERY_PROJECT")
    else:
        config["connection"]["data_project"] = config["connection"].get("project")

    if os.getenv("BIGQUERY_DATASET"):
        config["connection"]["dataset"] = os.getenv("BIGQUERY_DATASET")
    if os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
        config["connection"]["credentials_path"] = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")

    return config


def make_adapter(config: dict):
    """Create database adapter based on configuration."""
    driver = config["connection"]["driver"]

    if driver == "bigquery":
        return BigQueryAdapter(config["connection"])
    elif driver == "snowflake":
        raise NotImplementedError("Snowflake adapter not yet implemented")
    elif driver == "postgres":
        raise NotImplementedError("Postgres adapter not yet implemented")
    else:
        raise ValueError(f"Unknown database driver: {driver}")


@app.command()
def run(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)"),
    hybrid: bool = typer.Option(False, help="Use hybrid join discovery (historical + current analysis)"),
    mode: str = typer.Option("auto", help="Force specific mode: enrich_historical, validate_gaps, full_discovery")
):
    """
    Run the join discovery pipeline.

    This executes all stages: profile → candidates → metrics → graph → report
    Use --hybrid to enable intelligent hybrid mode with historical query analysis.
    """
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    logger.info("=" * 80)
    logger.info("joinmap - Universal Join Discovery Tool")
    logger.info("=" * 80)

    try:
        # Load configuration
        cfg = load_config(config)
        logger.info(f"Loaded configuration from {config}")

        # Create output directory
        out_path = Path(out)
        out_path.mkdir(parents=True, exist_ok=True)

        # Create database adapter
        db = make_adapter(cfg)
        logger.info(f"Using database driver: {cfg['connection']['driver']}")

        # Check if hybrid mode is requested
        if hybrid or cfg.get('hybrid', {}).get('enabled', False):
            logger.info("Loading HYBRID join discovery pipeline...")
            return _run_hybrid_pipeline(db, cfg, out_path, log_level, mode)
        else:
            logger.info("Loading TRADITIONAL join discovery pipeline...")
            return _run_traditional_pipeline(db, cfg, out_path, log_level)
            
    except Exception as e:
        logger.error(f"Pipeline failed: {e}", exc_info=True)
        raise


def _run_hybrid_pipeline(db, cfg: dict, out_path: Path, log_level: str, mode: str):
    """Run the hybrid join discovery pipeline."""
    logger = logging.getLogger(__name__)
    logger.info("Starting HYBRID join discovery pipeline...")
    logger.info("This combines historical query analysis with current data mining")
    
    try:
        # Override mode if specified
        if mode != "auto":
            logger.info(f"Forcing hybrid mode: {mode}")
            cfg['hybrid']['forced_mode'] = mode
        
        # Initialize hybrid pipeline
        hybrid_pipeline = HybridJoinDiscoveryPipeline(db, cfg, str(out_path))
        
        # Run hybrid analysis
        results = hybrid_pipeline.run()
        
        # Convert to traditional format for report generation
        prof_df, table_edges_df, paths_df, graph_summary = _convert_hybrid_results_to_traditional(results)
        
        # Generate report
        reporter = ReportGenerator(cfg, str(out_path))
        reporter.run_hybrid(prof_df, table_edges_df, paths_df, graph_summary, results)
        
        _log_results_summary(results)
        
    except Exception as e:
        logger.error(f"Hybrid pipeline failed: {e}", exc_info=True)
        logger.info("Falling back to traditional pipeline...")
        return _run_traditional_pipeline(db, cfg, out_path, log_level)


def _run_traditional_pipeline(db, cfg: dict, out_path: Path, log_level: str):
    """Run the traditional join discovery pipeline."""
    logger = logging.getLogger(__name__)
    logger.info("Starting TRADITIONAL join discovery pipeline...")
    
    try:
        with db:
            # Stage 1: Profile columns
            logger.info("\n" + "=" * 80)
            logger.info("Stage 1: Profiling Columns")
            logger.info("=" * 80)
            profiler = ColumnProfiler(db, cfg)
            prof_df = profiler.run(str(out_path))
            logger.info(f"Profiled {len(prof_df)} columns across tables")

        # Stage 2: Generate candidate pairs
        logger.info("\n" + "=" * 80)
        logger.info("Stage 2: Generating Candidate Pairs")
        logger.info("=" * 80)
        blocker = CandidateBlocker(db, cfg, str(out_path))
        cand_df = blocker.run(prof_df)
        logger.info(f"Generated {len(cand_df)} candidate pairs")

        # Stage 3: Probe overlaps
        logger.info("\n" + "=" * 80)
        logger.info("Stage 3: Probing Overlaps")
        logger.info("=" * 80)
        probe = OverlapProbe(db, cfg, str(out_path))
        shortlist_df = probe.run(cand_df)
        logger.info(f"Shortlisted {len(shortlist_df)} pairs with overlap")

        # Stage 4: Compute edge metrics
        logger.info("\n" + "=" * 80)
        logger.info("Stage 4: Computing Edge Metrics")
        logger.info("=" * 80)
        metrics_engine = EdgeMetricsEngine(db, cfg, str(out_path))
        edges_df = metrics_engine.run(shortlist_df)
        logger.info(f"Computed metrics for {len(edges_df)} edges")

        # Stage 4b: Score edges
        logger.info("\n" + "=" * 80)
        logger.info("Stage 4b: Scoring Edges")
        logger.info("=" * 80)
        scorer = EdgeScorer(cfg, str(out_path))
        scored_df, table_edges_df = scorer.run(edges_df)
        logger.info(f"Scored {len(scored_df)} edges, {len(table_edges_df)} table pairs")

        # Stage 5: Build graph and find paths
        logger.info("\n" + "=" * 80)
        logger.info("Stage 5: Building Graph & Finding Paths")
        logger.info("=" * 80)
        graph_builder = TableGraphBuilder(cfg)
        graph = graph_builder.build_graph(table_edges_df)
        graph_summary = graph_builder.get_graph_summary(graph)

        path_searcher = PathSearchEngine(cfg, str(out_path))
        paths_df = path_searcher.run(graph)
        logger.info(f"Found {len(paths_df)} multi-hop paths")

        # Stage 6: Generate report
        logger.info("\n" + "=" * 80)
        logger.info("Stage 6: Generating Report")
        logger.info("=" * 80)
        reporter = ReportGenerator(cfg, str(out_path))
        reporter.run(prof_df, table_edges_df, paths_df, graph_summary)
        logger.info("Generated reports (Markdown + HTML)")

        logger.info("\n" + "=" * 80)
        logger.info("Traditional pipeline completed successfully!")
        logger.info(f"Results saved to: {out_path.absolute()}")
        logger.info("=" * 80)
        
    except Exception as e:
        logger.error(f"Traditional pipeline failed: {e}", exc_info=True)
        raise

        logger.info("\n" + "=" * 80)
        logger.info("Pipeline completed successfully!")
        logger.info(f"Results saved to: {out_path.absolute()}")
        logger.info("=" * 80)

    except Exception as e:
        logger.error(f"Pipeline failed: {e}", exc_info=True)
        sys.exit(1)


@app.command()
def profile(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Profile columns across all tables."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    try:
        cfg = load_config(config)
        out_path = Path(out)
        out_path.mkdir(parents=True, exist_ok=True)

        db = make_adapter(cfg)
        with db:
            profiler = ColumnProfiler(db, cfg)
            prof_df = profiler.run(out)
            logger.info(f"Profiled {len(prof_df)} columns")

    except Exception as e:
        logger.error(f"Profiling failed: {e}", exc_info=True)
        sys.exit(1)


@app.command()
def candidates(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Generate candidate column pairs for join discovery."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    load_dotenv()
    cfg = load_config(config)

    # Load column profiles
    profiles_path = Path(out) / "column_profiles.csv"
    if not profiles_path.exists():
        logger.error(f"Column profiles not found at {profiles_path}. Run 'profile' first.")
        raise typer.Exit(1)

    import pandas as pd
    profile_df = pd.read_csv(profiles_path)
    logger.info(f"Loaded {len(profile_df)} column profiles")

    # Create database adapter and generate candidates
    db = make_adapter(cfg)
    with db:
        from joinmap.core.candidate_blocker import CandidateBlocker
        blocker = CandidateBlocker(db, cfg, out)
        candidates_df = blocker.run(profile_df)
        logger.info(f"Generated {len(candidates_df)} candidate pairs")


@app.command()
def probe(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Probe candidate pairs for overlap and create shortlist."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    load_dotenv()
    cfg = load_config(config)

    # Load candidate pairs
    candidates_path = Path(out) / "candidate_pairs.csv"
    if not candidates_path.exists():
        logger.error(f"Candidate pairs not found at {candidates_path}. Run 'candidates' first.")
        raise typer.Exit(1)

    import pandas as pd
    candidates_df = pd.read_csv(candidates_path)
    logger.info(f"Loaded {len(candidates_df)} candidate pairs")

    # Create database adapter and run overlap probe
    db = make_adapter(cfg)
    with db:
        from joinmap.core.overlap_probe import OverlapProbe
        probe_engine = OverlapProbe(db, cfg, out)
        shortlist_df = probe_engine.run(candidates_df)
        logger.info(f"Shortlisted {len(shortlist_df)} pairs with overlap")


@app.command()
def metrics(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Compute edge metrics for candidate pairs."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    load_dotenv()
    cfg = load_config(config)

    # Load shortlisted pairs
    shortlist_path = Path(out) / "shortlisted_pairs.csv"
    if not shortlist_path.exists():
        logger.error(f"Shortlisted pairs not found at {shortlist_path}. Run 'probe' first.")
        raise typer.Exit(1)

    import pandas as pd
    shortlist_df = pd.read_csv(shortlist_path)

    logger.info(f"Computing edge metrics for {len(shortlist_df)} shortlisted pairs...")

    # Create adapter and run metrics
    with make_adapter(cfg) as db:
        from joinmap.core.edge_metrics import EdgeMetricsEngine
        metrics_engine = EdgeMetricsEngine(db, cfg, out)
        edges_df = metrics_engine.run(shortlist_df)

    logger.info(f"Computed metrics for {len(edges_df)} edges")


@app.command()
def graph(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Build table graph and enumerate join paths."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)

    load_dotenv()
    cfg = load_config(config)

    # Load edge metrics
    edges_path = Path(out) / "column_edges.csv"
    if not edges_path.exists():
        logger.error(f"Edge metrics not found at {edges_path}. Run 'metrics' first.")
        raise typer.Exit(1)

    import pandas as pd
    edges_df = pd.read_csv(edges_path)
    logger.info(f"Loaded {len(edges_df)} edge metrics")

    # Score edges and build graph
    from joinmap.core.scorer import EdgeScorer
    from joinmap.core.graph_build import TableGraphBuilder
    from joinmap.core.path_search import PathSearchEngine
    
    scorer = EdgeScorer(cfg, out)
    scored_df, table_edges_df = scorer.run(edges_df)
    logger.info(f"Scored {len(scored_df)} edges, {len(table_edges_df)} table pairs")

    # Build graph and find paths
    graph_builder = TableGraphBuilder(cfg)
    graph = graph_builder.build_graph(table_edges_df)
    graph_summary = graph_builder.get_graph_summary(graph)

    path_searcher = PathSearchEngine(cfg, out)
    paths_df = path_searcher.run(graph)
    logger.info(f"Found {len(paths_df)} multi-hop paths")

    logger.info(f"Graph and path analysis completed successfully")


@app.command()
def report(
    config: str = typer.Option("config.yaml", help="Path to configuration file"),
    out: str = typer.Option("./out", help="Output directory"),
    log_level: str = typer.Option("INFO", help="Logging level")
):
    """Generate summary report from analysis results."""
    setup_logging(log_level)
    logger = logging.getLogger(__name__)
    
    cfg = load_config(config)
    
    # Load all intermediate results
    column_profiles_path = Path(out) / "column_profiles.csv"
    table_edges_path = Path(out) / "table_edges.csv"
    join_paths_path = Path(out) / "join_paths.csv"
    
    if not all(p.exists() for p in [column_profiles_path, table_edges_path, join_paths_path]):
        logger.error("Required result files not found. Run the full pipeline first.")
        raise typer.Exit(1)
        
    import pandas as pd
    prof_df = pd.read_csv(column_profiles_path)
    table_edges_df = pd.read_csv(table_edges_path)
    paths_df = pd.read_csv(join_paths_path)
    
    # Generate report
    from joinmap.core.graph_build import TableGraphBuilder
    from joinmap.core.reporter import ReportGenerator
    
    graph_builder = TableGraphBuilder(cfg)
    
    # Create a simple graph summary
    unique_tables = set(table_edges_df['table1']).union(set(table_edges_df['table2']))
    graph_summary = {
        'nodes': len(unique_tables),
        'edges': len(table_edges_df),
        'components': 1  # Assume connected for now
    }
    
    reporter = ReportGenerator(cfg, out)
    reporter.run(prof_df, table_edges_df, paths_df, graph_summary)
    logger.info("Generated reports (Markdown + HTML)")


def _convert_hybrid_results_to_traditional(results: dict):
    """Convert hybrid pipeline results to traditional format for reporting."""
    import pandas as pd
    
    # Try current analysis first (traditional/hybrid modes)
    if results.get('results') and results['results'].get('current_analysis') is not None:
        current = results['results']['current_analysis']
        return (
            current.get('profile_df', pd.DataFrame()),
            current.get('table_edges_df', pd.DataFrame()),
            pd.DataFrame(),  # paths_df - not generated in hybrid mode yet
            results.get('results', {}).get('graph_summary', {})
        )
    
    # Try historical analysis (enrich_historical mode)
    elif results.get('results') and results['results'].get('historical_analysis') is not None:
        historical_df = results['results']['historical_analysis']
        
        # Convert historical joins to传统 format expected by reporter
        if historical_df is not None and not historical_df.empty:
            # Map historical columns to expected format
            table_edges_df = historical_df[['table1', 'table2', 'column1', 'column2', 'join_type', 'confidence_score']].copy()
            table_edges_df = table_edges_df.rename(columns={
                'confidence_score': 'edge_score'
            })
            # Add required columns for reporter
            table_edges_df['match_ratio_a'] = 1.0  # Historical joins are perfect matches
            table_edges_df['match_ratio_b'] = 1.0
            table_edges_df['coverage_a_in_b'] = 0.85  # Default high coverage for historical joins
            table_edges_df['coverage_b_in_a'] = 0.85
            table_edges_df['orphan_rows_a'] = 0
            table_edges_df['orphan_rows_b'] = 0
            table_edges_df['table_a_profile'] = ''
            table_edges_df['table_b_profile'] = ''
            
            # Preserve historical scoring columns if they exist
            if 'frequency_score' not in table_edges_df.columns and 'query_count' in historical_df.columns:
                table_edges_df['frequency_score'] = historical_df['query_count'].values
            if 'recency_score' not in table_edges_df.columns and 'recency_score' in historical_df.columns:
                table_edges_df['recency_score'] = historical_df['recency_score'].values
            
            # Sort by confidence score
            table_edges_df = table_edges_df.sort_values('edge_score', ascending=False)
        else:
            table_edges_df = pd.DataFrame()
            
        return (
            pd.DataFrame(),  # profile_df - not available in historical mode
            table_edges_df,
            pd.DataFrame(),  # paths_df - not generated in hybrid mode yet
            {  # graph_summary
                'tables_analyzed': len(table_edges_df['table1'].unique()) + len(table_edges_df['table2'].unique()) if not table_edges_df.empty else 0,
                'join_edges_discovered': len(table_edges_df),
                'multi_hop_paths_found': 0,
                'pipeline_type': 'historical_enrichment'
            }
        )
    
    else:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), {}


def _log_results_summary(results: dict):
    """Log summary of hybrid pipeline results."""
    logger = logging.getLogger(__name__)
    logger.info("\n" + "=" * 80)
    logger.info("HYBRID PIPELINE SUMMARY")
    logger.info("=" * 80)
    logger.info(f"Mode Used: {results['mode_used']}")
    logger.info(f"Reasoning: {results['mode_reasoning']}")
    logger.info(f"Execution Time: {results['execution_time_minutes']:.1f} minutes (estimated: {results['estimated_time_minutes']} min)")
    
    if results.get('historical_metadata'):
        hist_meta = results['historical_metadata']
        logger.info(f"Historical Queries: {hist_meta.get('total_queries', 0)} queries available")
    
    if results.get('results') and results['results'].get('current_analysis'):
        current = results['results']['current_analysis']
        if current.get('table_edges_df') is not None:
            logger.info(f"Current Analysis: Found {len(current['table_edges_df'])} join relationships")
    
    logger.info("=" * 80)


def main():
    """Main entry point."""
    app()


if __name__ == "__main__":
    main()