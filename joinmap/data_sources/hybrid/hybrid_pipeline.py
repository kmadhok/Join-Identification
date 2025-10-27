
"""
Hybrid join discovery pipeline combining historical and current analysis.

This module orchestrates the three operating modes:
- enrich_historical: Fast enrichment of historical queries
- validate_gaps: Validation of historical with current data  
- full_discovery: Complete current pipeline (fallback)
"""

import logging
import pandas as pd
from typing import Dict, List, Optional, Tuple
from datetime import datetime

from ..historical.bigquery_jobs import BigQueryJobAnalyzer
from ..current.schema_analyzer import CurrentSchemaAnalyzer
from .mode_selector import HybridModeSelector

logger = logging.getLogger(__name__)


class HybridJoinDiscoveryPipeline:
    """
    Orchestrates hybrid join discovery across multiple data sources.
    
    This coordinates:
    1. Historical query parsing (if available)
    2. Current schema analysis
    3. Intelligent mode selection
    4. Execution of optimal strategy
    """
    
    def __init__(self, adapter, config: Dict, output_dir: str):
        """
        Initialize hybrid pipeline.
        
        Args:
            adapter: Database adapter
            config: Configuration dictionary
            output_dir: Output directory for results
        """
        self.adapter = adapter
        self.config = config
        self.output_dir = output_dir
        
        # Initialize components
        self.mode_selector = HybridModeSelector(config)
        # Pass the hybrid historical config to the analyzer
        hybrid_hist_config = config.get('hybrid', {}).get('historical', {})
        logger.debug(f"Hybrid historical config: {hybrid_hist_config}")
        # Merge with full config for database connection settings
        merged_config = {**config, **hybrid_hist_config}
        self.historical_analyzer = BigQueryJobAnalyzer(adapter, config)
        self.current_analyzer = CurrentSchemaAnalyzer(adapter, config)
        
        # Historical data cache
        self.historical_joins = None
        self.historical_metadata = None
        
    def run(self) -> Dict:
        """
        Run the hybrid join discovery pipeline.
        
        Returns:
            Dictionary with analysis results and metadata
        """
        logger.info("Starting hybrid join discovery pipeline...")
        
        start_time = datetime.now()
        
        with self.adapter:
            try:
                # Step 1: Analyze available data sources
                data_sources_analysis = self._analyze_data_sources()
                
                # Step 2: Select optimal mode
                mode_decision = self.mode_selector.select_optimal_mode(
                    data_sources_analysis['historical'],
                    data_sources_analysis['current']
                )
                
                # Step 3: Execute selected mode
                if mode_decision['mode'] == 'enrich_historical':
                    results = self._run_enrich_historical_mode(mode_decision)
                elif mode_decision['mode'] == 'validate_gaps':
                    results = self._run_validate_gaps_mode(mode_decision)
                else:
                    results = self._run_full_discovery_mode(mode_decision)
                
                end_time = datetime.now()
                execution_time = (end_time - start_time).total_seconds() / 60  # minutes
                
                final_results = {
                    'mode_used': mode_decision['mode'],
                    'mode_reasoning': mode_decision['reasoning'],
                    'mode_confidence': mode_decision['confidence'],
                    'execution_time_minutes': execution_time,
                    'estimated_time_minutes': mode_decision['estimated_time_minutes'],
                    'historical_metadata': data_sources_analysis['historical'],
                    'results': results
                }
                
                logger.info(f"Hybrid pipeline completed in {execution_time:.1f} minutes (estimated: {mode_decision['estimated_time_minutes']} min)")
            
                return final_results
                
            except Exception as e:
                logger.error(f"Error in hybrid pipeline: {e}", exc_info=True)
                # Fallback to full discovery
                return self._fallback_to_full_discovery()
    
    def _analyze_data_sources(self) -> Dict:
        """Analyze available data sources and their metadata."""
        logger.info("Analyzing available data sources...")
        
        # Analyze historical data availability
        historical_metadata = self._analyze_historical_sources()
        
        # Analyze current schema
        current_metadata = self._analyze_current_schema()
        
        return {
            'historical': historical_metadata,
            'current': current_metadata
        }
    
    def _analyze_historical_sources(self) -> Dict:
        """Analyze historical query data availability."""
        metadata = {
            'available': False,
            'source_type': None,
            'total_queries': 0,
            'last_query_date': None,
            'unique_tables': 0
        }
        
        # Try BigQuery job history first
        if self.historical_analyzer.is_available():
            metadata = self.historical_analyzer.get_metadata()
            logger.info(f"BigQuery job history available: {metadata['total_queries']} queries")
            return metadata
        
        # Try CSV file as fallback
        csv_file = self.config.get('hybrid', {}).get('historical', {}).get('sources', {}).get('csv_file')
        logger.info(f'🔍 Looking for CSV file: {csv_file}')
        
        if csv_file:
            import os
            from pathlib import Path
            
            # Handle relative paths - resolve from project root
            csv_path = Path(csv_file)
            
            if not csv_path.is_absolute():
                # If relative, try resolving from current directory and parent directories
                possible_paths = [
                    Path.cwd() / csv_path,  # Current working directory
                    Path(__file__).parent.parent.parent.parent / csv_path,  # Project root
                ]
                
                csv_file_found = None
                for path in possible_paths:
                    if path.exists():
                        csv_file_found = str(path)
                        break
                        
                csv_file = csv_file_found
            
            if csv_file and os.path.exists(csv_file):
                import pandas as pd
                try:
                    df = pd.read_csv(csv_file)
                    metadata.update({
                        'available': True,
                        'source_type': 'csv',
                        'total_queries': len(df),
                        'last_query_date': None,  # CSV doesn't have dates
                        'unique_tables': None  # Need LLM parsing to determine
                    })
                    logger.info(f"CSV historical data available: {metadata['total_queries']} queries from {csv_file}")
                except Exception as e:
                    logger.error(f"Error reading CSV file {csv_file}: {e}")
            else:
                logger.info(f"CSV file not found: {csv_file}")
        
        if not metadata['available']:
            logger.info("BigQuery job history not available and no CSV file found")
            
        return metadata
    
    def _analyze_current_schema(self) -> Dict:
        """Analyze current database schema."""
        try:
            # Get current schema information
            from ...core.profiler import ColumnProfiler
            profiler = ColumnProfiler(self.adapter, self.config)
            
            # Quick schema analysis to get table count
            schema_info = {
                'tables_count': 0,
                'available': True,
                'schema_last_modified': datetime.now()  # Placeholder
            }
            
            logger.info(f"Current schema analysis available")
            return schema_info
            
        except Exception as e:
            logger.error(f"Error analyzing current schema: {e}")
            return {'tables_count': 0, 'available': False}
    
    def _run_enrich_historical_mode(self, mode_decision: Dict) -> Dict:
        """Run enrich_historical mode (fastest)."""
        logger.info("Executing ENRICH_HISTORICAL mode...")
        
        # Step 1: Extract historical joins
        historical_joins_df = self.historical_analyzer.extract_join_patterns()
        self.historical_joins = historical_joins_df
        
        # Step 2: Get current tables for gap analysis
        current_tables = self._get_current_table_list()
        
        # Step 3: Analyze coverage gaps
        gap_analysis = self.mode_selector.analyze_coverage_gaps(
            historical_joins_df.to_dict('records') if not historical_joins_df.empty else [],
            current_tables
        )
        
        return {
            'historical_analysis': historical_joins_df,
            'gap_analysis': gap_analysis,
            'coverage_percentage': gap_analysis['coverage_percentage']
        }
    
    def _run_validate_gaps_mode(self, mode_decision: Dict) -> Dict:
        """Run validate_gaps mode (validation-focused)."""
        logger.info("Executing VALIDATE_GAPS mode...")
        
        # Step 1: Extract historical joins
        historical_joins_df = self.historical_analyzer.extract_join_patterns()
        
        # Step 2: Get current tables
        current_tables = self._get_current_table_list()
        
        # Step 3: Run current analysis for validation
        logger.info("Running current analysis to validate historical baseline...")
        current_results = self._run_current_analysis(only_validate=True)
        
        return {
            'historical_analysis': historical_joins_df,
            'current_analysis': current_results,
            'validation_summary': {'status': 'validation_completed'}
        }
    
    def _run_full_discovery_mode(self, mode_decision: Dict) -> Dict:
        """Run full_discovery mode (current pipeline only)."""
        logger.info("Executing FULL_DISCOVERY mode (current pipeline)...")
        
        # Run current analysis on full schema
        current_results = self._run_current_analysis(only_validate=False)
        
        return {
            'current_analysis': current_results,
            'historical_analysis': None
        }
    
    def _get_current_table_list(self) -> List[str]:
        """Get list of current tables in the database."""
        try:
            # Quick table listing
            dataset = self.config['connection']['dataset']
            project = self.config['connection']['project']
            
            sql = f"""
            SELECT table_name 
            FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES`
            WHERE table_type = 'BASE TABLE'
            ORDER BY table_name
            """
            
            result = self.adapter.query(sql)
            
            if hasattr(result, 'to_pandas'):
                df = result.to_pandas()
                tables = df['table_name'].tolist()
            else:
                tables = [row['table_name'] for row in result]
                
            logger.info(f"Found {len(tables)} current tables")
            return tables
            
        except Exception as e:
            logger.error(f"Error getting current table list: {e}")
            return []
    
    def _run_current_analysis(self, only_validate: bool = False) -> Dict:
        """Run the current join discovery analysis."""
        try:
            from ...core.profiler import ColumnProfiler
            from ...core.candidate_blocker import CandidateBlocker
            from ...core.overlap_probe import OverlapProbe
            from ...core.edge_metrics import EdgeMetricsEngine
            from ...core.scorer import EdgeScorer
        
            # Import and run existing pipeline components
            profiler = ColumnProfiler(self.adapter, self.config)
            blocker = CandidateBlocker(self.adapter, self.config, self.output_dir)
            probe = OverlapProbe(self.adapter, self.config, self.output_dir)
            metrics_engine = EdgeMetricsEngine(self.adapter, self.config, self.output_dir)
            scorer = EdgeScorer(self.config, self.output_dir)
            
            # Step 1: Profile columns
            profile_df = profiler.run(self.output_dir)
            
            # Step 2: Generate candidates  
            candidates_df = blocker.run(profile_df)
            
            # Step 3: Probe overlaps
            shortlist_df = probe.run(candidates_df)
            
            # Step 4: Compute metrics
            edges_df = metrics_engine.run(shortlist_df)
            
            # Step 5: Score edges
            scored_df, table_edges_df = scorer.run(edges_df)
            
            return {
                'profile_df': profile_df,
                'candidates_df': candidates_df,
                'shortlist_df': shortlist_df,
                'edges_df': edges_df,
                'table_edges_df': table_edges_df,
                'is_validation_only': only_validate
            }
            
        except Exception as e:
            logger.error(f"Error in current analysis: {e}", exc_info=True)
            return None
    
    def _fallback_to_full_discovery(self) -> Dict:
        """Fallback to full discovery if hybrid pipeline fails."""
        logger.warning("Falling back to full discovery mode due to error")
        
        try:
            current_results = self._run_current_analysis()
            return {
                'mode_used': 'full_discovery_fallback',
                'mode_reasoning': 'Hybrid pipeline failed, fell back to full discovery',
                'mode_confidence': 1.0,
                'results': {
                    'current_analysis': current_results,
                    'historical_analysis': None
                }
            }
        except Exception as e:
            logger.error(f"Full discovery fallback also failed: {e}")
            return {
                'mode_used': 'failed',
                'mode_reasoning': f'Both hybrid and full discovery failed: {e}',
                'mode_confidence': 0.0,
                'results': None
            }