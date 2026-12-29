-- Runs once, when the PostgreSQL volume is created. The migrations come later, so
-- the Viewer's read access is granted for every table their owner will create.
\getenv viewer_password VIEWER_POSTGRES_PASSWORD
CREATE ROLE agent_rca_viewer LOGIN PASSWORD :'viewer_password';
GRANT USAGE ON SCHEMA public TO agent_rca_viewer;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO agent_rca_viewer;
