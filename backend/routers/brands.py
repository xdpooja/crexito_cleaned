import uuid
from datetime import date, timedelta
from typing import List
import io
import csv
from fastapi.responses import StreamingResponse
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel
from db.database import get_db
from scraper.engine import run_brand_scrape

router = APIRouter()

class BrandRequest(BaseModel):
    name: str
    keywords: str = ""

@router.get("/")
async def get_brands():
    """List all watched brands."""
    async with get_db() as db:
        return await db.fetch("SELECT * FROM watched_brands ORDER BY name ASC")

@router.post("/")
async def add_brand(req: BrandRequest):
    """Add a new brand to watch list."""
    async with get_db() as db:
        try:
            await db.execute(
                "INSERT INTO watched_brands (name, keywords) VALUES ($1, $2)", 
                req.name, req.keywords
            )
            return {"status": "success", "brand": req.name}
        except Exception as e:
            if "UNIQUE" in str(e) or "already exists" in str(e).lower():
                raise HTTPException(400, "Brand already being watched")
            raise HTTPException(500, str(e))

@router.patch("/{name}/keywords")
async def update_brand_keywords(name: str, req: BrandRequest):
    """Update preferred keywords for a brand."""
    async with get_db() as db:
        await db.execute("UPDATE watched_brands SET keywords=$1 WHERE name=$2", req.keywords, name)
        return {"status": "updated", "brand": name, "keywords": req.keywords}

@router.delete("/{name}")
async def delete_brand(name: str):
    """Stop watching a brand."""
    async with get_db() as db:
        await db.execute("DELETE FROM watched_brands WHERE name=$1", name)
        return {"status": "deleted", "brand": name}

@router.post("/scrape")
async def trigger_brand_scrape(background_tasks: BackgroundTasks, region: str = "india", days: int = 1):
    """Trigger a scrape for all watched brands."""
    async with get_db() as db:
        brands = await db.fetch("SELECT name, keywords FROM watched_brands")
        if not brands:
            raise HTTPException(400, "No brands to scrape. Add some first.")
        
        # We pass a list of dicts or a tailored structure to the engine
        brand_data = [{"name": b["name"], "keywords": b["keywords"]} for b in brands]
        
        # Guard: check running jobs
        already_running = await db.fetchval(
            "SELECT COUNT(*) FROM scrape_jobs WHERE status='running' AND sector != '__enrichment__'"
        )
        if already_running >= 2:
            raise HTTPException(409, "Server busy. Try again later.")

        job_id = str(uuid.uuid4())
        date_to = date.today()
        date_from = date_to - timedelta(days=days)

        await db.execute("""
            INSERT INTO scrape_jobs (id, sector, region, date_from, date_to, status)
            VALUES ($1, $2, $3, $4, $5, 'pending')
        """, job_id, "brand_tracker", region, date_from, date_to)

        background_tasks.add_task(
            run_brand_scrape,
            job_id=job_id,
            brands=brand_data,
            region=region,
            date_from=date_from,
            date_to=date_to
        )

        return {"job_id": job_id, "status": "queued", "brands": [b["name"] for b in brand_data]}

@router.get("/download/{name}")
async def download_brand_articles(name: str):
    """Download all articles for a specific brand as CSV."""
    async with get_db() as db:
        # We query by checking if the sector field exactly matches the brand_name. 
        # (This is due to the recent fix tagging them in engine.py)
        articles = await db.fetch("SELECT * FROM articles WHERE sector=$1 ORDER BY published_at DESC", name)
        
        if not articles:
            raise HTTPException(404, detail="No scraped articles found for this brand yet.")
        
        output = io.StringIO()
        writer = csv.writer(output)
        
        # Header
        writer.writerow(["ID", "Title", "URL", "Author", "Agency", "Published_At", "Word_Count", "Summary", "Body_Preview"])
        
        for a in articles:
            body_preview = a['full_body'][:300] + "..." if a.get('full_body') else ""
            writer.writerow([
                a['id'],
                a['title'],
                a['url'],
                a.get('author', ''),
                a.get('agency', ''),
                a.get('published_at', ''),
                a.get('word_count', 0),
                a.get('summary', ''),
                body_preview
            ])
            
        output.seek(0)
        
        return StreamingResponse(
            output,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={name.replace(' ', '_')}_articles.csv"}
        )

@router.get("/download/{name}/excel")
async def download_brand_articles_excel(name: str):
    """Download all articles for a specific brand as Excel."""
    from openpyxl import Workbook
    import io
    async with get_db() as db:
        articles = await db.fetch("SELECT * FROM articles WHERE sector=$1 ORDER BY published_at DESC", name)
        
        if not articles:
            raise HTTPException(404, detail="No scraped articles found for this brand yet.")
        
        wb = Workbook(write_only=True)
        ws = wb.create_sheet("Articles")
        
        ws.append(["ID", "Title", "URL", "Author", "Agency", "Published_At", "Word_Count", "Summary", "Body_Preview"])
        
        def sanitize(val):
            if not isinstance(val, str): return val
            return "".join(c for c in val if c.isprintable() or c in ['\n', '\r', '\t'])

        for a in articles:
            body_preview = a['full_body'][:300] + "..." if a.get('full_body') else ""
            ws.append([
                str(a['id']),
                sanitize(a['title']),
                sanitize(a['url']),
                sanitize(a.get('author', '')),
                sanitize(a.get('agency', '')),
                sanitize(str(a.get('published_at', ''))),
                a.get('word_count', 0),
                sanitize(a.get('summary', '')),
                sanitize(body_preview)
            ])
            
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        
        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={name.replace(' ', '_')}_articles.xlsx"}
        )
