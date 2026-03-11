import sqlite3, os
DB_PATH = os.path.abspath('news_scraper.db')
conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
cur.execute("SELECT * FROM scrape_jobs WHERE status = 'running' ORDER BY started_at DESC LIMIT 5")
rows = cur.fetchall()
for row in rows:
    print(f"ID: {row['id']} | Sector: {row['sector']} | Region: {row['region']} | Dates: {row['date_from']} to {row['date_to']} | Found: {row['total_found']} | Status: {row['status']}")
conn.close()
