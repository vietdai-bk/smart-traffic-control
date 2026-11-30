from app.db.session import normalize_url


def test_supabase_urls_use_psycopg3():
    tail = "u:p@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
    assert normalize_url(f"postgresql://{tail}") == f"postgresql+psycopg://{tail}"
    assert normalize_url(f"postgres://{tail}") == f"postgresql+psycopg://{tail}"
    assert normalize_url(f"postgresql+psycopg://{tail}") == f"postgresql+psycopg://{tail}"
    assert normalize_url("sqlite:///x.db") == "sqlite:///x.db"
