import json

# Simulation of query building logic from engine.py
SEARCH_MODIFIERS = [
    "news", "latest", "update", "report", "analysis", "market", "policy", "regulation",
    "research", "innovation", "trending", "forecast", "announcement", "investment",
    "funding", "startup", "expert", "interview", "review", "growth", "challenge", "impact",
    "press release", "summit", "conference", "breakthrough", "scandal", "lawsuit",
    "acquisition", "merger", "partnership", "collaboration", "patent", "earnings",
    "exclusive", "leaked", "roadmap", "demo", "unveiled", "launched", "unveiling",
    "rumor", "speculation", "leak", "investigation", "case study", "white paper",
]

def simulate_sector_queries(keywords, region):
    queries = []
    # Simplified simulation of the logic in engine.py
    for kw in keywords:
        for mod in SEARCH_MODIFIERS:
            queries.append(f'"{kw}" {mod} {region}')
    return queries

def simulate_brand_queries(brand_name, extra_keywords):
    modifiers = [
        "", "news", "startup", "funding", "acquisition", "revenue", "IPO", "investment", "growth",
        "fintech", "payments", "technology", "founder", "CEO", "valuation", "profit",
        "loss", "market share", "partnership", "integration", "software", "update", "launch",
        "feature", "hiring", "layoffs", "employees", "office", "expansion", "global",
        "round", "series A", "series B", "series C", "unicorn", "decacorn", "economy",
        "stocks", "shares", "board", "director", "resignation", "appointment", "award",
        "recognition", "lawsuit", "regulation", "RBI", "compliance", "security", "breach"
    ]
    search_keywords = [brand_name]
    if extra_keywords:
        search_keywords.extend([k.strip() for k in extra_keywords.split(',') if k.strip()])
    
    queries = []
    for kw in search_keywords:
        for mod in modifiers:
            if mod:
                queries.append(f'intitle:"{kw}" {mod}')
            else:
                queries.append(f'intitle:"{kw}"')
    return queries

# Test with "finance" sector (50+ keywords in sectors.json)
with open('sectors.json', 'r') as f:
    sectors = json.load(f)
finance_kws = sectors.get('finance', [])
sector_queries = simulate_sector_queries(finance_kws, 'india')
print(f"Total queries for 'finance' sector: {len(sector_queries)}")
print(f"Total potential requests (10 languages): {len(sector_queries) * 10}")

# Test with a sample brand
brand_queries = simulate_brand_queries('Cred', 'fintech, payments, credit card')
print(f"\nTotal queries for brand 'Cred': {len(brand_queries)}")
print(f"Total potential requests (10 languages): {len(brand_queries) * 10}")
