# 📁 CSV Historical Queries Feature

## Quick Start

1. **Create a CSV file** with your historical query logs
2. **Update config.yaml** to point to your CSV file
3. **Run joinmap** - it will automatically use CSV instead of BigQuery job history

## Configuration

```yaml
hybrid:
  enabled: true
  historical:
    lookback_days: 30
    sources:
      bigquery_jobs: false  # Disable BigQuery
      csv_file: ./queries/historical_queries.csv  # Enable CSV
```

## CSV Format

### Required Columns
- `query_text` or `query`: The SQL query text
- `timestamp` (optional): When query was executed
- `user_email` (optional): Who ran the query
- `job_id` (optional): Unique query identifier

### Accepted Column Name Variations
| Common Names | Standard Name |
|-------------|---------------|
| sql, query, statement | query_text |
| created_at, executed_at, date | timestamp |
| user, username, email | user_email |
| auto-generated | job_id |

### Sample CSV
```csv
query_text,timestamp,user_email
"SELECT o.order_id FROM orders o INNER JOIN customers c ON o.customer_id = c.customer_id",2023-12-01T10:30:00Z,user@example.com
"SELECT u.user_id FROM users u LEFT JOIN orders o ON u.user_id = o.user_id",2023-12-01T12:15:00Z,admin@example.com
```

## Use Cases

✅ **Exported Query Logs**: From PostgreSQL, MySQL, DataDog, etc.  
✅ **Custom Query Analytics**: Your own query tracking system  
✅ **Testing & Development**: Sample data for pipeline validation  
✅ **Permission Bypass**: When BigQuery job history isn't accessible  
✅ **Cleaned Data**: Curated subset of production queries  

## Features

🔍 **Smart Column Detection**: Automatically finds query text and timestamps  
📅 **Date Filtering**: Respects lookback_days configuration  
📊 **Metadata Extraction**: Counts queries, tables, unique users  
⚡ **Performance**: Limits queries with max_queries_to_analyze  
🔄 **Fallback**: Uses BigQuery if CSV not found  
🛡️ **Error Handling**: Graceful degradation on malformed CSV  

## Running with CSV

```bash
# Method 1: Configure in config.yaml
python -m joinmap.cli run

# Method 2: Override via environment
export HISTORICAL_CSV_FILE=/path/to/my/queries.csv
python -m joinmap.cli run
```

The system will automatically detect and use your CSV file!
