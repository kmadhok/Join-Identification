# joinmap - Universal Join Discovery Tool

**Automatically discover join relationships across unknown relational databases**

joinmap is a data-driven tool that analyzes database schemas and data to discover valid join paths between tables, without requiring prior knowledge of the database structure. It's designed for data engineers and analysts who need to understand and navigate unfamiliar databases.

## Features

- **Automatic Join Discovery**: Identifies valid single-hop and multi-hop joins
- **BigQuery Native**: Optimized for Google BigQuery with SQL pushdown
- **AI-Assisted**: Uses Gemini LLM for intelligent column name matching
- **Scalable**: Handles tables with millions of rows using approximate algorithms
- **Multi-Hop Paths**: Finds join sequences up to 4 hops
- **Shape Classification**: Identifies relationship types (1:1, M:1, M:N)
- **Comprehensive Metrics**: Coverage, orphan rates, match ratios for every edge
- **Transparent**: All metrics backed by SQL queries, LLM prompts saved for audit

## Quick Start

### Prerequisites

- Python 3.11 or higher
- Google Cloud project with BigQuery access
- Gemini API key (for name normalization)

### Installation

```bash
# Clone or download the repository
cd join_infer

# Create and activate virtual environment
python3.11 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -e .
```

### Setup

1. **Configure environment variables**:

```bash
cp .env.template .env
# Edit .env and add your credentials:
# GEMINI_API_KEY=your-gemini-api-key
# GOOGLE_CLOUD_PROJECT=your-gcp-project
# BIGQUERY_DATASET=your-dataset
```

2. **Configure joinmap**:

Edit `config.yaml` to specify your database and preferences:

```yaml
connection:
  driver: bigquery
  project: my-gcp-project
  dataset: my_dataset

include_tables:
  - "sales.*"
  - "dim_*"
exclude_tables:
  - "*_staging"
  - "*_tmp"
```

### Run the Pipeline

```bash
# Run complete analysis
joinmap run --config config.yaml --out ./results

# Or run individual stages
joinmap profile --config config.yaml --out ./results
joinmap candidates --config config.yaml --out ./results
# ... etc
```

### View Results

Results are saved to the output directory:

```
results/
├── column_profiles.csv          # Column statistics
├── candidate_pairs.csv          # Blocked candidates
├── shortlisted_pairs.csv        # Pairs with overlap
├── column_edges_scored.csv      # All scored edges
├── table_edges.csv              # Best edge per table pair
├── join_paths.csv               # Multi-hop join paths
├── report.md                    # Human-readable summary
├── report.html                  # Styled HTML version
└── prompts/                     # LLM audit trail
    ├── synonym_clusters_prompt.txt
    └── synonym_clusters_response.txt
```

## How It Works

joinmap uses a **6-stage pipeline**:

### 1. Profile
Gathers statistics for all columns:
- Row count
- Distinct count (using `APPROX_COUNT_DISTINCT`)
- Null rate
- Uniqueness

### 2. Block
Generates candidate pairs using three strategies:
- **Type blocking**: Only compare compatible data types
- **Name blocking**: Match similar column names
- **Sketch blocking** (optional): MinHash/LSH for large schemas

### 3. Probe
Quick validation using overlap checks:
- Sample 200 distinct values from column A
- Check how many exist in column B
- Keep pairs with ≥1 match

### 4. Metrics
Compute detailed join quality metrics for each pair:
- **Coverage**: What % of A's values exist in B?
- **Orphan rate**: What % of A's rows have no match in B?
- **Match ratios**: What % of rows can join?
- **Uniqueness**: Is the column a unique key?

### 5. Score & Graph
Apply scoring formula and build table graph:
```
edge_score =
  0.35 × coverage_a_in_b +
  0.15 × coverage_b_in_a +
  0.15 × match_ratio_a +
  0.05 × match_ratio_b +
  0.15 × (1 if unique_key else 0) +
  0.10 × name_similarity -
  0.10 × orphan_rate -
  0.05 × null_penalty -
  0.10 × (1 if M:N else 0)
```

### 6. Find Paths & Report
Enumerate multi-hop join paths and generate reports:
- Find all paths up to 4 hops
- Score paths by bottleneck edge × shape penalty × length penalty
- Generate Markdown and HTML reports

## CLI Commands

### `run` - Complete Pipeline
```bash
joinmap run --config config.yaml --out ./results --log-level INFO
```

### `profile` - Column Profiling Only
```bash
joinmap profile --config config.yaml --out ./results
```

### Individual Stages
```bash
joinmap candidates --config config.yaml --out ./results
joinmap metrics --config config.yaml --out ./results
joinmap graph --config config.yaml --out ./results
joinmap report --config config.yaml --out ./results
```

## Configuration Reference

### Connection Settings

```yaml
connection:
  driver: bigquery                          # Database type
  project: my-gcp-project                   # GCP project ID
  dataset: my_dataset                       # BigQuery dataset
  credentials_path: /path/to/key.json       # Optional service account key
  location: US                              # BigQuery location
```

### Profiling Settings

```yaml
profiling:
  sample_rows: 0                            # 0 = full scan; else sample size
  min_distinct_keep: 10                     # Skip low-cardinality columns
  use_approx_distinct: true                 # Use APPROX_COUNT_DISTINCT
```

### Blocking Settings

```yaml
blocking:
  use_name_block: true                      # Use name similarity
  use_sketch_block: true                    # Use MinHash/LSH
  minhash:
    num_hashes: 64                          # MinHash signature size
    sample_distinct: 20000                  # Sample size for sketching
    lsh_threshold: 0.3                      # Jaccard similarity threshold
```

### Probe Settings

```yaml
probes:
  sample_distinct_per_col: 200              # Sample size for overlap probe
  require_hits: 1                           # Minimum overlaps to keep pair
```

### Metrics Settings

```yaml
metrics:
  cov_threshold: 0.95                       # Minimum coverage for acceptance
  orphan_rate_max: 0.05                     # Maximum orphan rate
  min_edge_score: 0.65                      # Minimum score to keep edge
```

### Graph Settings

```yaml
graph:
  max_hops: 4                               # Maximum path length
  degree_cap: 10                            # Max edges per node
  alpha_len_penalty: 0.92                   # Length penalty (score *= alpha^hops)
  shape_penalties:
    "1:1": 1.00
    "M:1": 0.95
    "1:M": 0.95
    "M:N": 0.75
```

### LLM Settings

```yaml
llm:
  enabled: true                             # Use Gemini for name normalization
  provider: gemini
  model: gemini-2.0-flash-001               # Gemini model
  temperature: 0.0                          # Deterministic output
  max_tokens: 2000
  save_prompts: true                        # Save to out/prompts/ for audit
```

### Report Settings

```yaml
report:
  top_edges: 50                             # Number of top edges in report
  top_paths: 50                             # Number of top paths in report
  html: true                                # Generate HTML report
```

## Output Files Explained

### column_edges_scored.csv
All discovered column-level joins with complete metrics:
- `table1`, `column1`, `table2`, `column2`
- `coverage_a_in_b`, `coverage_b_in_a`
- `orphan_rate_a`, `match_ratio_a`, `match_ratio_b`
- `uniq_a`, `uniq_b`, `null_rate_a`, `null_rate_b`
- `shape` (1:1, M:1, 1:M, M:N)
- `edge_score` (0-1)

### table_edges.csv
Best join edge per table pair:
- `table1`, `table2`
- `best_column1`, `best_column2`
- `shape`, `edge_score`
- `num_supporting_cols` (how many column pairs support this join)
- `evidence_refs` (list of supporting column pairs)

### join_paths.csv
Multi-hop join sequences:
- `start_table`, `end_table`, `hops`
- `path_tables` (sequence of tables)
- `path_cols` (columns used at each hop)
- `path_shapes` (relationship types at each hop)
- `bottleneck_edge_score` (weakest link in chain)
- `path_score` (overall path quality)
- `has_mn` (contains M:N join?)
- `notes` (warnings and recommendations)

## Architecture

```
joinmap/
├── adapters/           # Database abstraction layer
│   ├── base.py        # Abstract interface
│   └── bigquery.py    # BigQuery implementation
├── core/              # Core analysis logic
│   ├── profiler.py              # Column statistics
│   ├── name_normalizer.py       # Name matching + LLM
│   ├── sketcher.py              # MinHash/LSH
│   ├── candidate_blocker.py     # Pair generation
│   ├── overlap_probe.py         # Quick validation
│   ├── edge_metrics.py          # Detailed metrics
│   ├── scorer.py                # Edge scoring
│   ├── graph_build.py           # Table graph
│   ├── path_search.py           # Multi-hop paths
│   └── reporter.py              # Report generation
├── sql/
│   └── templates.sql  # SQL query templates
└── cli.py             # Command-line interface
```

## Design Principles

### 1. SQL Pushdown First
All heavy computation happens in BigQuery. Python only orchestrates and processes aggregated results. This enables analysis of tables with millions of rows.

### 2. Transparent LLM Usage
- Gemini is used only for column name normalization
- Never decides join validity (metrics do that)
- All prompts and responses saved to `out/prompts/` for transparency
- Can be disabled via config

### 3. Metrics-Driven Decisions
Every recommendation is backed by quantitative metrics:
- Coverage ≥ 95% indicates strong inclusion dependency
- Orphan rate ≤ 5% suggests enforced foreign key
- All metrics available in CSV for manual review

### 4. Progressive Filtering
Reduces search space at each stage:
- Profile: 500 columns
- Block: 7K candidates (from 125K possible)
- Probe: 2K with overlap (from 7K)
- Metrics: Full analysis on 2K (not 125K!)

Result: ~60x cost reduction

## Performance

Typical performance for a 20-table dataset (each with 1M rows):

| Stage | Time | Queries |
|-------|------|---------|
| Profile | 5-10 min | 500 (1 per column) |
| Block | 2-3 min | 1 (Gemini API call) |
| Probe | 10-15 min | 7,000 (quick lookups) |
| Metrics | 20-30 min | ~10K (detailed) |
| Graph & Paths | <1 min | 0 (in-memory) |
| **Total** | **~45 min** | **~17K queries** |

All queries use `APPROX_COUNT_DISTINCT` and sampling where possible to minimize cost.

## Important Caveats

1. **Approximate Algorithms**: Uses probabilistic methods (MinHash, `APPROX_COUNT_DISTINCT`) for speed
2. **Data Quality Dependent**: Garbage data yields unreliable results
3. **Sampling**: Large tables may be sampled for probing and sketching
4. **No Guarantees**: Always validate critical joins manually before production use
5. **M:N Joins**: May indicate missing junction tables or data quality issues
6. **LLM Variability**: Gemini responses may vary between runs (temperature=0 minimizes this)

## Troubleshooting

### "No tables found to profile"
- Check `include_tables` and `exclude_tables` patterns in config
- Verify dataset exists and you have read permissions
- Ensure glob patterns are correct (e.g., `"sales.*"` not `sales.*`)

### "Gemini API key not set"
```bash
export GEMINI_API_KEY=your-key-here
# Or add to .env file
```

### "Query cost too high"
- Reduce `sample_rows` in profiling config
- Set `use_approx_distinct: true`
- Narrow scope with `include_tables` patterns

### "Too many candidate pairs"
- Enable `use_sketch_block: true` for large schemas
- Increase `lsh_threshold` to be more selective
- Use stricter name matching

### "No paths found"
- Check if `min_edge_score` is too high
- Review `table_edges.csv` to see if any edges were discovered
- Verify tables actually have related data

## Contributing

Contributions are welcome! Areas for improvement:
- Add Snowflake and Postgres adapters
- Implement composite key detection
- Add more sophisticated path ranking
- Improve HTML report visualizations
- Add integration tests with synthetic data

## License

MIT License - See LICENSE file for details

## Acknowledgments

Built using:
- [google-cloud-bigquery](https://github.com/googleapis/python-bigquery) - BigQuery Python client
- [google-genai](https://github.com/googleapis/python-genai) - Gemini API client
- [NetworkX](https://networkx.org/) - Graph algorithms
- [datasketch](https://github.com/ekzhu/datasketch) - MinHash/LSH
- [Typer](https://typer.tiangolo.com/) - CLI framework

---

**Questions or issues?** Open an issue on GitHub or contact the maintainers.
