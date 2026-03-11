import sqlite3
import pandas as pd
from datetime import datetime

# Database path
DB_PATH = 'news_scraper.db'
OUTPUT_FILE = 'AI_Sector_December.xlsx'

def export_december_ai_data():
    try:
        # Connect to the SQLite database
        conn = sqlite3.connect(DB_PATH)
        
        # Query to fetch Artificial Intelligence sector articles from December 2026
        # The published_at timestamp might be string ISO format or datetime
        query = """
            SELECT title, url, agency, author, published_at, sector, region, word_count, summary
            FROM articles 
            WHERE 
                (sector = 'artificial intelligence' OR sector = 'AI')
                AND published_at >= '2026-12-01' 
                AND published_at < '2027-01-01'
            ORDER BY published_at DESC
        """
        
        # Add fallback for previous year if there's no data for 2026 yet
        fallback_query = """
            SELECT title, url, agency, author, published_at, sector, region, word_count, summary
            FROM articles 
            WHERE 
                (sector = 'artificial intelligence' OR sector = 'AI')
                AND published_at >= '2025-12-01' 
                AND published_at < '2026-01-01'
            ORDER BY published_at DESC
        """
        
        print("Querying December 2026 AI articles...")
        df = pd.read_sql_query(query, conn)
        
        if df.empty:
            print("No articles found for December 2026. Checking December 2025 as fallback...")
            df = pd.read_sql_query(fallback_query, conn)
            
        if df.empty:
            print("No articles found for December in either year.")
            
            # Let's just find ALL AI articles to see what we have
            all_ai = pd.read_sql_query("SELECT COUNT(*) as cnt, MIN(published_at) as earliest, MAX(published_at) as latest FROM articles WHERE sector = 'artificial intelligence'", conn)
            print(f"Total AI articles in DB: {all_ai.iloc[0]['cnt']}")
            print(f"Date range: {all_ai.iloc[0]['earliest']} to {all_ai.iloc[0]['latest']}")
            
            # Try parsing dates more dynamically if they aren't strict ISO strings
            all_ai_df = pd.read_sql_query("SELECT * FROM articles WHERE sector = 'artificial intelligence'", conn)
            # Convert published_at to datetime objects
            if not all_ai_df.empty:
                all_ai_df['published_at'] = pd.to_datetime(all_ai_df['published_at'], errors='coerce')
                # Filter for December of any year
                december_articles = all_ai_df[all_ai_df['published_at'].dt.month == 12]
                df = december_articles
        
        if not df.empty:
            # Export to Excel
            df.to_excel(OUTPUT_FILE, index=False, engine='openpyxl')
            print(f"Successfully exported {len(df)} articles to {OUTPUT_FILE}")
        else:
            print("Export failed: No December AI data exists in the database.")
            
    except Exception as e:
        print(f"Error occurred: {e}")
    finally:
        if 'conn' in locals():
            conn.close()

if __name__ == "__main__":
    export_december_ai_data()
