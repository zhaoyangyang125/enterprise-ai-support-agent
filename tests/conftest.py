"""Keep HTTP trace writes out of the developer's business database."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture(autouse=True)
def isolated_trace_store(request, monkeypatch):
    if not hasattr(request.module, "app"):
        yield
        return
    from app.db.models import Base
    from app.main import app

    if getattr(request.module, "app", None) is not app:
        yield
        return
    tmp_path = request.getfixturevalue("tmp_path")
    engine = create_engine("sqlite:///" + (tmp_path / "requests.db").as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(app.state, "trace_session_factory", factory, raising=False)
    try:
        yield factory
    finally:
        engine.dispose()
