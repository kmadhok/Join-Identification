-- SQL Templates for Join Metrics
-- These templates are used by the edge metrics engine to compute join quality metrics
-- Templates use Jinja2 syntax for parameterization

-- Template: distinct_overlap
-- Computes the count of distinct values that appear in both columns
-- Parameters: full_table1, quoted_col1, full_table2, quoted_col2
-- Returns: overlap_distinct (INT64)
SELECT COUNT(DISTINCT A.{{ quoted_col1 }}) AS overlap_distinct
FROM {{ full_table1 }} A
JOIN {{ full_table2 }} B
  ON A.{{ quoted_col1 }} = B.{{ quoted_col2 }}
WHERE A.{{ quoted_col1 }} IS NOT NULL
  AND B.{{ quoted_col2 }} IS NOT NULL;

-- Template: coverage_stats
-- Computes coverage metrics: |A|, |B|, |A∩B|, cov(A in B), cov(B in A)
-- Parameters: full_table1, quoted_col1, full_table2, quoted_col2
-- Returns: distinct_a, distinct_b, overlap_distinct, cov_a_in_b, cov_b_in_a
WITH distinct_counts AS (
  SELECT
    (SELECT COUNT(DISTINCT {{ quoted_col1 }})
     FROM {{ full_table1 }}
     WHERE {{ quoted_col1 }} IS NOT NULL) AS distinct_a,
    (SELECT COUNT(DISTINCT {{ quoted_col2 }})
     FROM {{ full_table2 }}
     WHERE {{ quoted_col2 }} IS NOT NULL) AS distinct_b,
    (SELECT COUNT(DISTINCT A.{{ quoted_col1 }})
     FROM {{ full_table1 }} A
     JOIN {{ full_table2 }} B ON A.{{ quoted_col1 }} = B.{{ quoted_col2 }}
     WHERE A.{{ quoted_col1 }} IS NOT NULL
       AND B.{{ quoted_col2 }} IS NOT NULL) AS overlap_distinct
)
SELECT
  distinct_a,
  distinct_b,
  overlap_distinct,
  SAFE_DIVIDE(overlap_distinct, distinct_a) AS cov_a_in_b,
  SAFE_DIVIDE(overlap_distinct, distinct_b) AS cov_b_in_a
FROM distinct_counts;

-- Template: row_match_ratios
-- Computes what fraction of rows in each table have matching join keys
-- Parameters: full_table1, quoted_col1, full_table2, quoted_col2
-- Returns: match_ratio_a, match_ratio_b, rows_a, rows_b
WITH row_counts AS (
  SELECT
    (SELECT COUNT(*) FROM {{ full_table1 }}) AS rows_a,
    (SELECT COUNT(*) FROM {{ full_table2 }}) AS rows_b,
    (SELECT COUNT(DISTINCT A.{{ quoted_col1 }})
     FROM {{ full_table1 }} A
     WHERE A.{{ quoted_col1 }} IN (
       SELECT DISTINCT {{ quoted_col2 }}
       FROM {{ full_table2 }}
       WHERE {{ quoted_col2 }} IS NOT NULL
     )) AS matched_distinct_a,
    (SELECT COUNT(*)
     FROM {{ full_table1 }} A
     WHERE A.{{ quoted_col1 }} IN (
       SELECT DISTINCT {{ quoted_col2 }}
       FROM {{ full_table2 }}
       WHERE {{ quoted_col2 }} IS NOT NULL
     )) AS matched_rows_a,
    (SELECT COUNT(*)
     FROM {{ full_table2 }} B
     WHERE B.{{ quoted_col2 }} IN (
       SELECT DISTINCT {{ quoted_col1 }}
       FROM {{ full_table1 }}
       WHERE {{ quoted_col1 }} IS NOT NULL
     )) AS matched_rows_b
)
SELECT
  SAFE_DIVIDE(matched_rows_a, rows_a) AS match_ratio_a,
  SAFE_DIVIDE(matched_rows_b, rows_b) AS match_ratio_b,
  rows_a,
  rows_b
FROM row_counts;

-- Template: orphan_count
-- Counts "orphan" rows in table A (rows where the join key doesn't exist in table B)
-- Parameters: full_table1, quoted_col1, full_table2, quoted_col2
-- Returns: orphan_count, orphan_rate, rows_a
WITH orphans AS (
  SELECT COUNT(*) AS orphan_count
  FROM {{ full_table1 }} A
  LEFT JOIN {{ full_table2 }} B
    ON A.{{ quoted_col1 }} = B.{{ quoted_col2 }}
  WHERE B.{{ quoted_col2 }} IS NULL
    AND A.{{ quoted_col1 }} IS NOT NULL
),
total_rows AS (
  SELECT COUNT(*) AS rows_a
  FROM {{ full_table1 }}
  WHERE {{ quoted_col1 }} IS NOT NULL
)
SELECT
  orphans.orphan_count,
  SAFE_DIVIDE(orphans.orphan_count, total_rows.rows_a) AS orphan_rate,
  total_rows.rows_a
FROM orphans, total_rows;

-- Template: uniqueness_check
-- Checks if columns have unique values (i.e., distinct_count == row_count)
-- Parameters: full_table, quoted_col
-- Returns: row_count, distinct_count, is_unique
SELECT
  COUNT(*) AS row_count,
  COUNT(DISTINCT {{ quoted_col }}) AS distinct_count,
  COUNT(*) = COUNT(DISTINCT {{ quoted_col }}) AS is_unique
FROM {{ full_table }}
WHERE {{ quoted_col }} IS NOT NULL;

-- Template: null_rate
-- Computes the null rate for a column
-- Parameters: full_table, quoted_col
-- Returns: null_count, total_count, null_rate
SELECT
  SUM(CASE WHEN {{ quoted_col }} IS NULL THEN 1 ELSE 0 END) AS null_count,
  COUNT(*) AS total_count,
  SAFE_DIVIDE(
    SUM(CASE WHEN {{ quoted_col }} IS NULL THEN 1 ELSE 0 END),
    COUNT(*)
  ) AS null_rate
FROM {{ full_table }};

-- Template: composite_sample_overlap
-- Checks overlap for composite keys (2-column pairs) using a sample
-- Parameters: full_table1, quoted_col1a, quoted_col1b, full_table2, quoted_col2a, quoted_col2b, sample_limit
-- Returns: overlap_count
WITH sample_a AS (
  SELECT DISTINCT {{ quoted_col1a }}, {{ quoted_col1b }}
  FROM {{ full_table1 }}
  WHERE {{ quoted_col1a }} IS NOT NULL
    AND {{ quoted_col1b }} IS NOT NULL
  LIMIT {{ sample_limit }}
)
SELECT COUNT(*) AS overlap_count
FROM sample_a A
JOIN {{ full_table2 }} B
  ON A.{{ quoted_col1a }} = B.{{ quoted_col2a }}
  AND A.{{ quoted_col1b }} = B.{{ quoted_col2b }}
WHERE B.{{ quoted_col2a }} IS NOT NULL
  AND B.{{ quoted_col2b }} IS NOT NULL;
