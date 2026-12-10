-- Esquema de Kaja (PostgreSQL). Idempotente: se aplica en cada arranque.

CREATE TABLE IF NOT EXISTS negocios (
    id SERIAL PRIMARY KEY,
    nombre TEXT NOT NULL,
    direccion TEXT NOT NULL DEFAULT '',
    registro_comerciante TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT 'basico',
    estado TEXT NOT NULL DEFAULT 'activo' CHECK (estado IN ('activo', 'prueba', 'suspendido')),
    ath_public_token TEXT,
    ath_private_token TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usuarios (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER REFERENCES negocios(id),
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('dueno', 'cajero', 'creador')),
    active INTEGER NOT NULL DEFAULT 1,
    totp_secret TEXT,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login TEXT,
    CHECK ((role = 'creador') = (negocio_id IS NULL))
);

CREATE TABLE IF NOT EXISTS auth_failures (
    ip TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_failures_ip ON auth_failures(ip, created_at);

-- negocio_id se llena solo con el negocio de la sesión.
CREATE TABLE IF NOT EXISTS products (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER NOT NULL DEFAULT nullif(current_setting('kaja.negocio_id', true), '')::int REFERENCES negocios(id),
    name TEXT NOT NULL,
    category TEXT DEFAULT 'General',
    price DOUBLE PRECISION NOT NULL,
    stock INTEGER NOT NULL DEFAULT 0,
    low_stock_threshold INTEGER NOT NULL DEFAULT 5,
    ivu_rate DOUBLE PRECISION NOT NULL DEFAULT 0.115,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_negocio ON products(negocio_id);

CREATE TABLE IF NOT EXISTS sales (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER NOT NULL DEFAULT nullif(current_setting('kaja.negocio_id', true), '')::int REFERENCES negocios(id),
    created_at TEXT NOT NULL,
    subtotal DOUBLE PRECISION NOT NULL,
    ivu DOUBLE PRECISION NOT NULL,
    total DOUBLE PRECISION NOT NULL,
    payment_method TEXT NOT NULL,
    ath_reference TEXT,
    usuario TEXT,
    taxable DOUBLE PRECISION,
    exempt DOUBLE PRECISION,
    ivu_state DOUBLE PRECISION,
    ivu_municipal DOUBLE PRECISION,
    voided_at TEXT,
    void_reason TEXT,
    voided_by TEXT,
    client_id TEXT,
    offline INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sales_negocio_created ON sales(negocio_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sales_client_id ON sales(negocio_id, client_id) WHERE client_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS sale_items (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER NOT NULL DEFAULT nullif(current_setting('kaja.negocio_id', true), '')::int REFERENCES negocios(id),
    sale_id INTEGER NOT NULL REFERENCES sales(id),
    product_id INTEGER,
    product_name TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price DOUBLE PRECISION NOT NULL,
    line_total DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sale_items_sale_id ON sale_items(sale_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER NOT NULL DEFAULT nullif(current_setting('kaja.negocio_id', true), '')::int REFERENCES negocios(id),
    created_at TEXT NOT NULL,
    usuario TEXT NOT NULL,
    action TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_negocio ON audit_log(negocio_id, id);

CREATE TABLE IF NOT EXISTS ath_payments (
    id SERIAL PRIMARY KEY,
    negocio_id INTEGER NOT NULL DEFAULT nullif(current_setting('kaja.negocio_id', true), '')::int REFERENCES negocios(id),
    created_at TEXT NOT NULL,
    usuario TEXT NOT NULL,
    ecommerce_id TEXT,
    auth_token TEXT,
    cart TEXT NOT NULL,
    total DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    reference TEXT,
    sale_id INTEGER REFERENCES sales(id),
    message TEXT
);

-- Aislamiento entre negocios: RLS forzada (aplica también al dueño de las tablas).
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['products', 'sales', 'sale_items', 'audit_log', 'ath_payments'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = t AND policyname = 'por_negocio') THEN
            EXECUTE format(
                'CREATE POLICY por_negocio ON %I USING ('
                '  negocio_id = nullif(current_setting(''kaja.negocio_id'', true), '''')::int'
                '  OR current_setting(''kaja.consola'', true) = ''on'''
                ') WITH CHECK ('
                '  negocio_id = nullif(current_setting(''kaja.negocio_id'', true), '''')::int'
                ')', t);
        END IF;
    END LOOP;
END $$;
