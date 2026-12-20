-- The dashboard auth routes and the deployment preflight already require
-- these objects. Older installations provisioned them outside migrations.
-- Do not seed identities, grant roles, or change existing accounts.
CREATE TABLE IF NOT EXISTS public.users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Match the Docker Desktop and OCI bootstrap checks for new installations.
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON public.users (lower(email));
