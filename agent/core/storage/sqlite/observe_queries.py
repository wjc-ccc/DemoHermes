"""Read-only projections; construction never initializes or migrates a database."""
from .database import Database
from .catalog import list_catalog, read_table_page

class ObserveQueries:
    def __init__(self, db: Database, *, config=None):
        from agent.types.observability import ObservabilityConfig
        self.config = config or ObservabilityConfig()
        self.db = db

    def catalog(self):
        return list_catalog({"agent": self.db.path})

    def table_page(self, table, *, limit=None, offset=0):
        limit = self.config.default_page_size if limit is None else limit
        return read_table_page({"agent": self.db.path},"agent",table,limit=limit,offset=offset,config=self.config)
