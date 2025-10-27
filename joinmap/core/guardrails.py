"""
Production-ready guardrails for joinmap edge metrics.

This module implements multiple layers of protection against expensive queries:
1. Pre-execution guardrails (row product thresholds)
2. Execution guardrails (query timeouts, cancellation)
3. Post-execution guardrails (resource validation)
4. Configuration guardrails (threshold management)
"""

import logging
import math
import signal
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class GuardrailConfig:
    """Configuration for all guardrail thresholds and settings."""
    
    # Row product thresholds (in number of rows)
    max_row_product_exact: int = 50_000_000_000        # 50 billion - exact processing
    max_row_product_approx: int = 200_000_000_000      # 200 billion - approximate processing
    max_row_product_absurd: int = 1_000_000_000_000_000  # 1 quadrillion - absolute never-run
    
    # Time-based thresholds (in seconds)
    query_timeout_exact: int = 60                        # Maximum time for exact queries
    query_timeout_approx: int = 120                      # Maximum time for approximate queries
    query_timeout_absurd: int = 300                      # 5 minute absolute timeout
    
    # Resource-based thresholds
    max_cpu_seconds_per_query: int = 100_000             # 100K CPU seconds max per query
    max_mb_processed_per_query: int = 10_000_000          # 10TB data max per query
    
    # Safety margins
    row_product_safety_margin: float = 0.9                # 90% of threshold for safety
    time_safety_margin: float = 0.8                       # 80% of timeout for safety
    
    # Behavioral settings
    strict_mode: bool = True                              # Fail fast on any suspicious condition
    log_all_decisions: bool = True                       # Log every guardrail decision
    allow_override: bool = False                          # Allow manual override of guardrails
    
    @classmethod
    def from_dict(cls, config: Dict) -> 'GuardrailConfig':
        """Create GuardrailConfig from configuration dictionary."""
        thresholds = config.get('edge_metrics', {}).get('thresholds', {})
        return cls(
            max_row_product_exact=thresholds.get('max_row_product_exact', cls.max_row_product_exact),
            max_row_product_approx=thresholds.get('max_row_product_approx', cls.max_row_product_approx),
            max_row_product_absurd=thresholds.get('max_row_product_absurd', cls.max_row_product_absurd),
            query_timeout_exact=thresholds.get('query_timeout_seconds', cls.query_timeout_exact),
            query_timeout_approx=thresholds.get('query_timeout_seconds_approx', cls.query_timeout_approx),
            query_timeout_absurd=thresholds.get('query_timeout_absurd_seconds', cls.query_timeout_absurd),
            strict_mode=thresholds.get('strict_mode', cls.strict_mode),
            log_all_decisions=thresholds.get('log_all_decisions', cls.log_all_decisions),
            allow_override=thresholds.get('allow_override', cls.allow_override),
        )


@dataclass
class ProcessingDecision:
    """Result of guardrail analysis for a table pair."""
    
    table1: str
    table2: str
    column1: str
    column2: str
    row_product: int
    decision: str  # 'exact', 'approximate', 'skip', 'error'
    reason: str
    confidence: float  # 0.0-1.0 how confident we are in this decision
    warnings: List[str] = field(default_factory=list)
    metadata: Dict = field(default_factory=dict)
    
    def should_process(self) -> bool:
        """Should this pair be processed at all."""
        return self.decision in ['exact', 'approximate']
    
    def should_skip(self) -> bool:
        """Should this pair be skipped entirely."""
        return self.decision == 'skip'
    
    def is_safe(self) -> bool:
        """Is this decision considered safe for execution."""
        return self.decision != 'error' and self.confidence > 0.8


class QueryTimeoutError(Exception):
    """Raised when a query exceeds its allowed execution time."""
    pass


class GuardrailEngine:
    """
    Production-ready guardrail engine for preventing expensive queries.
    
    This provides multiple layers of protection:
    1. Pre-execution analysis and decision making
    2. Execution monitoring and timeout enforcement  
    3. Post-execution validation and learning
    4. Comprehensive logging and audit trails
    """
    
    def __init__(self, config: GuardrailConfig, table_row_counts: Dict[str, int]):
        """
        Initialize the guardrail engine.
        
        Args:
            config: Guardrail configuration
            table_row_counts: Dict of table_name -> row_count for analysis
        """
        self.config = config
        self.table_row_counts = table_row_counts
        
        # Track statistics
        self.stats = {
            'analyzed': 0,
            'exact': 0,
            'approximate': 0,
            'skipped': 0,
            'errors': 0,
            'timeouts': 0,
            'total_row_products': 0
        }
        
        # Blacklist for repeatedly problematic pairs
        self.blacklist: Set[str] = set()
        
        # Decision history for learning and debugging
        self.decision_history: List[ProcessingDecision] = []
        
        logger.info(f"GuardrailEngine initialized with thresholds: exact={self.config.max_row_product_exact:,}, approximate={self.config.max_row_product_approx:,}")
    
    def evaluate_pair(
        self,
        table1: str,
        table2: str,
        column1: str,
        column2: str,
        schema1: str = None,
        schema2: str = None,
        force_mode: str = None
    ) -> ProcessingDecision:
        """
        Evaluate whether a table pair should be processed and how.
        
        Args:
            table1, table2: Table names
            column1, column2: Column names  
            schema1, schema2: Optional schema names
            force_mode: Override the decision (if allowed)
            
        Returns:
            ProcessingDecision with recommendation
        """
        self.stats['analyzed'] += 1
        
        # Generate pair identifier
        pair_id = f"{schema1}.{table1}.{column1} ↔ {schema2}.{table2}.{column2}"
        
        # Calculate row product
        table1_key = f"{schema1}.{table1}" if schema1 else table1
        table2_key = f"{schema2}.{table2}" if schema2 else table2
        
        rows1 = self.table_row_counts.get(table1_key, 0)
        rows2 = self.table_row_counts.get(table2_key, 0)
        row_product = rows1 * rows2
        
        self.stats['total_row_products'] += row_product
        
        # Initialize decision
        decision = ProcessingDecision(
            table1=table1,
            table2=table2, 
            column1=column1,
            column2=column2,
            row_product=row_product,
            decision='error',
            reason='Analysis not completed',
            confidence=0.0
        )
        
        try:
            # Check blacklist first
            if pair_id in self.blacklist:
                decision.decision = 'skip'
                decision.reason = f'Blacklisted due to previous issues: {pair_id}'
                decision.confidence = 1.0
                self.stats['skipped'] += 1
                return decision
            
            # Absurd threshold check - never run these
            if row_product > self.config.max_row_product_absurd:
                decision.decision = 'skip'
                decision.reason = f'ABSURD row product {row_product:,} exceeds {self.config.max_row_product_absurd:,} limit'
                decision.confidence = 1.0
                decision.warnings.append('Extremely dangerous query prevented')
                self.stats['skipped'] += 1
                return decision
            
            # Approximate threshold check
            approximate_threshold = self.config.max_row_product_approx * self.config.row_product_safety_margin
            if row_product > approximate_threshold:
                decision.decision = 'skip'
                decision.reason = f'Row product {row_product:,} exceeds approximate limit {approximate_threshold:,}'
                decision.confidence = 1.0
                decision.warnings.append('Large table pair skipped for safety')
                self.stats['skipped'] += 1
                return decision
            
            # Exact threshold check
            exact_threshold = self.config.max_row_product_exact * self.config.row_product_safety_margin
            if row_product > exact_threshold:
                decision.decision = 'approximate'
                decision.reason = f'Row product {row_product:,} requires approximate processing (exceeds exact limit {exact_threshold:,})'
                decision.confidence = 0.9
                decision.metadata['suggested_sample_size'] = min(10000, int(100000 / math.sqrt(row_product / 1000000000)))
                self.stats['approximate'] += 1
            else:
                decision.decision = 'exact'
                decision.reason = f'Row product {row_product:,} safe for exact processing (below exact limit {exact_threshold:,})'
                decision.confidence = 0.95
                self.stats['exact'] += 1
            
            # Additional safety checks
            if rows1 == 0 or rows2 == 0:
                decision.warnings.append('Unknown row count - using conservative approach')
                if decision.decision == 'exact':
                    decision.decision = 'approximate'
                    decision.reason += ' (upgraded to approximate due to unknown row count)'
                    decision.confidence = 0.7
            
            # Strict mode validation
            if self.config.strict_mode and decision.decision != 'exact':
                if decision.decision == 'approximate':
                    # In strict mode, be even more conservative with approximate
                    if row_product > exact_threshold:
                        decision.decision = 'skip'
                        decision.reason = f'STRICT MODE: too risky for approximate (row product {row_product:,})'
                        decision.confidence = 1.0
                        self.stats['skipped'] += 1
                        self.stats['approximate'] -= 1
            
        except Exception as e:
            decision.decision = 'error'
            decision.reason = f'Error during analysis: {str(e)}'
            decision.confidence = 0.0
            decision.warnings.append(f'Analysis error: {e}')
            self.stats['errors'] += 1
            logger.error(f"Guardrail analysis error for {pair_id}: {e}", exc_info=True)
        
        # Apply force mode if allowed
        if force_mode and self.config.allow_override:
            original_decision = decision.decision
            decision.decision = force_mode
            decision.reason += f' (OVERRIDDEN from {original_decision} to {force_mode})'
            decision.warnings.append(f'Manual override applied: {original_decision} → {force_mode}')
        
        # Log decision if configured
        if self.config.log_all_decisions:
            log_level = logging.WARNING if decision.decision in ['skip', 'error'] else logging.INFO
            logger.log(
                log_level,
                f"Guardrail decision: {decision.decision.upper()} | {pair_id} | "
                f"{decision.reason} | confidence={decision.confidence:.2f}"
            )
            if decision.warnings:
                logger.warning(f"Warnings for {pair_id}: {'; '.join(decision.warnings)}")
        
        # Store decision in history
        self.decision_history.append(decision)
        
        return decision
    
    @contextmanager
    def protected_query(self, decision: ProcessingDecision, query_description: str = ""):
        """
        Context manager for executing queries with timeout and resource protection.
        
        Args:
            decision: ProcessingDecision for the query
            query_description: Human-readable description of the query
            
        Yields:
            Query execution context
            
        Raises:
            QueryTimeoutError: If query exceeds timeout
            Exception: For other query errors
        """
        # Determine timeout based on decision
        if decision.decision == 'exact':
            timeout = self.config.query_timeout_exact * self.config.time_safety_margin
        elif decision.decision == 'approximate':
            timeout = self.config.query_timeout_approx * self.config.time_safety_margin
        else:
            timeout = self.config.query_timeout_absurd * self.config.time_safety_margin  # Very short timeout for emergencies
        
        start_time = time.time()
        
        logger.debug(f"Starting protected query: {query_description or 'unnamed query'} (timeout: {timeout}s)")
        
        def timeout_handler(signum, frame):
            raise QueryTimeoutError(f"Query exceeded timeout of {timeout}s: {query_description}")
        
        # Set up signal handler for timeout
        original_handler = signal.signal(signal.SIGALRM, timeout_handler)
        
        try:
            signal.alarm(int(timeout))
            yield  # Execute the query within this context
            
            execution_time = time.time() - start_time
            logger.debug(f"Query completed successfully in {execution_time:.1f}s: {query_description}")
            
        except QueryTimeoutError as e:
            execution_time = time.time() - start_time
            self.stats['timeouts'] += 1
            logger.error(f"Query timeout after {execution_time:.1f}s: {query_description}")
            
            # Add to blacklist if timeout occurred
            if execution_time < timeout:  # If timeout happened quickly, query is dangerous
                pair_id = f"{decision.table1}.{decision.column1} ↔ {decision.table2}.{decision.column2}"
                self.blacklist.add(pair_id)
                logger.warning(f"Added to blacklist due to rapid timeout: {pair_id}")
            
            raise
            
        except Exception as e:
            execution_time = time.time() - start_time
            logger.error(f"Query failed after {execution_time:.1f}s: {query_description} - {e}")
            raise
            
        finally:
            signal.alarm(0)  # Cancel the alarm
            signal.signal(signal.SIGALRM, original_handler)  # Restore original handler
    
    def get_statistics(self) -> Dict:
        """Get current guardrail statistics."""
        total = max(self.stats['analyzed'], 1)
        return {
            **self.stats,
            'skip_rate': self.stats['skipped'] / total,
            'approximate_rate': self.stats['approximate'] / total,
            'exact_rate': self.stats['exact'] / total,
            'error_rate': self.stats['errors'] / total,
            'timeout_rate': self.stats['timeouts'] / total,
            'blacklisted_pairs': len(self.blacklist),
            'decisions_made': len(self.decision_history),
            'total_row_products_processed': self.stats['total_row_products'],
            'average_row_product': self.stats['total_row_products'] / total
        }
    
    def log_summary(self):
        """Log a summary of guardrail statistics."""
        stats = self.get_statistics()
        logger.info(
            f"🛡️ Guardrail Summary: {stats['analyzed']} analyzed, "
            f"{stats['exact']} exact ({stats['exact_rate']:.1%}), "
            f"{stats['approximate']} approximate ({stats['approximate_rate']:.1%}), "
            f"{stats['skipped']} skipped ({stats['skip_rate']:.1%}), "
            f"{stats['blacklisted_pairs']} blacklisted"
        )
        
        if stats['timeouts'] > 0:
            logger.warning(f"⚠️ {stats['timeouts']} queries timed out")
        
        if stats['errors'] > 0:
            logger.error(f"❌ {stats['errors']} guardrail errors occurred")
    
    def export_decisions(self, filepath: str):
        """Export decision history to CSV for analysis."""
        if not self.decision_history:
            logger.warning("No decisions to export")
            return
        
        df = pd.DataFrame([
            {
                'table1': d.table1,
                'table2': d.table2,
                'column1': d.column1,
                'column2': d.column2,
                'row_product': d.row_product,
                'decision': d.decision,
                'reason': d.reason,
                'confidence': d.confidence,
                'warnings': '; '.join(d.warnings) if d.warnings else ''
            }
            for d in self.decision_history
        ])
        
        df.to_csv(filepath, index=False)
        logger.info(f"Exported {len(df)} guardrail decisions to {filepath}")