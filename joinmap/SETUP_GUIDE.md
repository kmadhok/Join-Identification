# 🚀 Quick Setup Guide - LLM-Enhanced Join Discovery

## ✅ **Fixed Issues:**
- ✅ Logger scope issue resolved
- ✅ BigQuery database context fixed  
- ✅ Indentation errors corrected

## 📁 **File Setup:**

### 1. **Your CSV File**
```bash
# Place your historical queries here:
joinmap/queries/historical_queries.csv

# Format:
query_text
"SELECT o.order_id FROM orders o INNER JOIN users u ON o.user_id = u.user_id"
"WITH temp AS (SELECT user_id FROM users) SELECT * FROM temp t JOIN orders o ON t.user_id = o.user_id"
```

### 2. **Gemini API Key**
```bash
# Add to join_infer/.env:
GEMINI_API_KEY=your-gemini-api-key-here
```

### 3. **Configuration Already Set**
```yaml
# joinmap/config.yaml - Already configured for:
hybrid:
  historical:
    sources:
      csv_file: ./queries/historical_queries.csv  # ✅ CSV enabled
      bigquery_jobs: false                       # ✅ BigQuery disabled
    llm:
      enabled: true                              # ✅ LLM enabled
      model: gemini-2.0-flash-001               # ✅ Fast model
      schema_file: ./schema/enhanced_schema_example.json
```

## 🎯 **Ready to Run:**

1. **Add your API key** to `.env`
2. **Replace sample CSV** with your queries (or test with sample)
3. **Update schema** if needed (already has full table names)

```bash
# From join_infer folder:
python -m joinmap.cli run --hybrid
```

## 🔥 **What Will Happen:**
1. **Load CSV queries** from `queries/historical_queries.csv`
2. **Use Gemini Flash** to analyze complex SQL (CTEs, nested queries)
3. **Trace column lineage** through CTE chains
4. **Validate against schema** (full project.dataset.table names)
5. **Return join relationships** with confidence scores

## 🛠️ **Sample Schema (already created):**
```json
{
  "your-project.your_dataset.users": ["user_id", "email", "name"],
  "your-project.your_dataset.orders": ["order_id", "user_id", "total"],
  "your-project.your_dataset.events": ["user_id", "browser", "device_type"]
}
```

## 🎉 **Get Started:**
```bash
# Set API key:
echo "GEMINI_API_KEY=your-key-here" >> join_infer/.env

# Test with sample data:
python -m joinmap.cli run --hybrid
```

Everything is configured and ready! 🚀🐶
