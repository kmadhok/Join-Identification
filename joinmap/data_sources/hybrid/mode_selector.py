
"""
Intelligent mode selector for hybrid join discovery.

This module analyzes available data sources and recommends the optimal
strategy for join discovery based on historical query availability,
chema freshness, and other factors.
"""

import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class HybridModeSelector:
    """
    Selects the optimal join discovery mode based on available data sources.
    
    Modes:
    - enrich_historical: Historical queries + targeted current analysis (fastest)
    - validate_gaps: Historical queries + comprehensive validation 
    - full_discovery: Complete current pipeline (no historical)
    """
    
    def __init__(self, config: Dict):
        """Initialize mode selector with configuration."""
        self.config = config
        
        # Thresholds for decision making
        self.historical_recency_threshold = config.get('hybrid', {}).get('historical_recency_days', 30)
        self.min_queries_threshold = config.get('hybrid', {}).get('min_queries_threshold', 100)
        self.schema_freshness_threshold = config.get('hybrid', {}).get('schema_freshness_days', 7)
        self.coverage_gap_threshold = config.get('hybrid', {}).get('coverage_gap_threshold', 0.2)
        
    def select_optimal_mode(self, historical_metadata: Dict, current_metadata: Dict) -> Dict:
        """
        Select the optimal join discovery mode.
        
        Args:
            historical_metadata: Information about historical query availability
            current_metadata: Information about current schema
            
        Returns:
            Dict with mode selection and reasoning
        """
        logger.info("Analyzing data sources to select optimal mode...")
        
        # Check if mode is forced in configuration
        if hasattr(self, 'forced_mode') or (self.config.get('hybrid', {}).get('forced_mode')):
            forced_mode = getattr(self, 'forced_mode', None) or self.config['hybrid']['forced_mode']
            valid_modes = ['enrich_historical', 'validate_gaps', 'full_discovery']
            
            if forced_mode in valid_modes:
                logger.info(f"Using forced mode: {forced_mode}")
                return {
                    'mode': forced_mode,
                    'confidence': 1.0,
                    'reasoning': f'Mode forced by user: {forced_mode}',
                    'factors': {},
                    'estimated_time_minutes': self._estimate_time(forced_mode, {})
                }
            else:
                logger.warning(f"Invalid forced mode: {forced_mode}, using auto selection")
        
        # Extract key factors
        factors = self._extract_decision_factors(historical_metadata, current_metadata)
        
        # Apply decision rules
        decision = self._apply_decision_rules(factors)
        
        logger.info(f"Selected mode: {decision['mode']} - {decision['reasoning']}")
        
        return decision
    
    def _extract_decision_factors(self, historical_metadata: Dict, current_metadata: Dict) -> Dict:
        """Extract factors for decision making."""
        factors = {
            'historical_available': historical_metadata.get('available', False),
            'historical_query_count': historical_metadata.get('total_queries', 0),
            'historical_last_query': historical_metadata.get('last_query_date'),
            'historical_age_days': None,
            'current_tables_count': current_metadata.get('tables_count', 0),
            'schema_last_modified': current_metadata.get('schema_last_modified'),
            'schema_age_days': None
        }
        
        # Calculate ages
        now = datetime.now()
        
        if factors['historical_last_query'] and factors['historical_last_query'] != 'unknown':
            if isinstance(factors['historical_last_query'], str):
                try:
                    factors['historical_last_query'] = datetime.fromisoformat(factors['historical_last_query'].replace('Z', '+00:00'))
                    factors['historical_age_days'] = (now - factors['historical_last_query']).days
                except ValueError:
                    # If date parsing fails, set to None
                    factors['historical_last_query'] = None
                    factors['historical_age_days'] = None
        else:
            factors['historical_last_query'] = None
            factors['historical_age_days'] = None
        
        if factors['schema_last_modified'] and factors['schema_last_modified'] != 'unknown':
            if isinstance(factors['schema_last_modified'], str):
                try:
                    factors['schema_last_modified'] = datetime.fromisoformat(factors['schema_last_modified'].replace('Z', '+00:00'))
                except ValueError:
                    factors['schema_last_modified'] = None
            factors['schema_age_days'] = (now - factors['schema_last_modified']).days
        
        return factors
    
    def _apply_decision_rules(self, factors: Dict) -> Dict:
        """Apply rules to select optimal mode."""
        
        # Rule 1: No historical data available
        if not factors['historical_available']:
            return {
                'mode': 'full_discovery',
                'confidence': 1.0,
                'reasoning': 'No historical query data available, using complete pipeline',
                'factors': factors,
                'estimated_time_minutes': self._estimate_time('full_discovery', factors)
            }
        
        # Rule 2: Insufficient historical queries  
        if factors['historical_query_count'] < self.min_queries_threshold:
            return {
                'mode': 'full_discovery', 
                'confidence': 0.9,
                'reasoning': f'Historical queries ({factors["historical_query_count"]}) below threshold ({self.min_queries_threshold})',
                'factors': factors,
                'estimated_time_minutes': self._estimate_time('full_discovery', factors)
            }
        
        # Rule 3: Fresh historical queries + fresh schema -> ENRICH mode
        if (factors['historical_age_days'] is not None and 
            factors['historical_age_days'] <= self.historical_recency_threshold and
            factors.get('schema_age_days', 0) <= self.schema_freshness_threshold):
            
            return {
                'mode': 'enrich_historical',
                'confidence': 0.95,
                'reasoning': f'Recent historical queries ({factors["historical_age_days"]} days old) with fresh schema ({factors.get("schema_age_days", 0)} days old)',
                'factors': factors,
                'estimated_time_minutes': self._estimate_time('enrich_historical', factors)
            }
        
        # Rule 4: Old historical queries or schema drift -> VALIDATE mode
        if (factors['historical_age_days'] and 
            factors['historical_age_days'] > self.historical_recency_threshold):
            
            return {
                'mode': 'validate_gaps',
                'confidence': 0.85,
                'reasoning': f'Historical queries ({factors["historical_age_days"]} days old) may be stale, validating with current data',
                'factors': factors,
                'estimated_time_minutes': self._estimate_time('validate_gaps', factors)
            }
        
        # Default: ENRICH mode
        return {
            'mode': 'enrich_historical',
            'confidence': 0.7,
            'reasoning': 'Historical data available, using enrich mode',
            'factors': factors,
            'estimated_time_minutes': self._estimate_time('enrich_historical', factors)
        }
    
    def _estimate_time(self, mode: str, factors: Dict) -> int:
        """Estimate execution time in minutes for the selected mode."""
        base_times = {
            'full_discovery': 120,  # 2 hours current pipeline
            'enrich_historical': 12,  # 12 minutes fast enrich
            'validate_gaps': 32     # 32 minutes validation
        }
        
        # Adjust based on data size
        tables_multiplier = min(factors.get('current_tables_count', 10) / 20, 3.0)
        
        estimated = base_times.get(mode, 60) * tables_multiplier
        return int(estimated)
    
    def analyze_coverage_gaps(self, historical_joins: Dict, current_tables: List[str]) -> Dict:
        """
        Analyze coverage gaps between historical data and current schema.
        
        Args:
            historical_joins: Join patterns from historical analysis
            current_tables: List of current table names
            
        Returns:
            Analysis of what's missing from historical coverage
        """
        if not historical_joins:
            return {
                'missing_tables': set(current_tables),
                'coverage_percentage': 0.0,
                'total_gaps': len(current_tables),
                'needs_full_analysis': True
            }
        
        # Extract tables from historical joins
        historical_tables = set()
        for join in historical_joins:
            historical_tables.add(join['table1'])
            historical_tables.add(join['table2'])
        
        # Find gaps
        missing_tables = set(current_tables) - historical_tables
        coverage_percentage = len(historical_tables & set(current_tables)) / len(current_tables) if current_tables else 0
        
        return {
            'missing_tables': missing_tables,
            'coverage_percentage': coverage_percentage,
            'total_gaps': len(missing_tables),
            'needs_full_analysis': coverage_percentage < (1 - self.coverage_gap_threshold)
        }
    
    def recommend_optimization(self, current_analysis: Dict, historical_analysis: Dict, 
                             mode_decision: Dict) -> List[Dict]:
        """
        Recommend optimizations based on analysis.
        
        Returns list of optimization suggestions with priority.
        """
        recommendations = []
        
        # High frequency joins to prioritize
        if historical_analysis is not None and len(historical_analysis) > 0:
            top_joins = historical_analysis.head(5) if hasattr(historical_analysis, 'head') else historical_analysis[:5]
            for join in top_joins:
                recommendations.append({
                    'type': 'optimize_frequency',
                    'priority': 'high',
                    'description': f"Optimize {join['table1']}.{join['column1']} = {join['table2']}.{join['column2']} join",
                    'impact': 'High traffic join pattern'
                })
        
        # Low confidence joins to investigate
        if current_analysis is not None and len(current_analysis) > 0:
            low_confidence = current_analysis[current_analysis.get('edge_score', 0) < 0.5] if hasattr(current_analysis, '__getitem__') else []
            for join in low_confidence:
                recommendations.append({
                    'type': 'investigate_low_confidence', 
                    'priority': 'medium',
                    'description': f"Review {join.get('table1', 'table1')} ↔ {join.get('table2', 'table2')} relationship",
                    'impact': 'Potentially invalid join relationship'
                })
        
        return recommendations
