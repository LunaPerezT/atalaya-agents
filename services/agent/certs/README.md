# Certificados raíz públicos (no secretos)

`supabase-root-ca.crt`: CA raíz de Supabase para verificar el certificado de Postgres con
`sslmode=verify-full` (SEC-63). Se descarga del panel del proyecto (Database → Settings → SSL
Configuration → Download certificate) y se guarda aquí con ese nombre. La imagen la copia a
`/app/certs/` y `PGSSLROOTCERT` apunta a ella (libpq y psycopg la usan). Es un certificado
público: puede ir en git. Nunca dejes aquí claves privadas.
