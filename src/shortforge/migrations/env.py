"""Alembic environment. Migrations run from db.init_db() on an existing, locked connection."""
from alembic import context

context.configure(connection=context.config.attributes["connection"], target_metadata=None)
with context.begin_transaction():
    context.run_migrations()
