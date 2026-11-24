CREATE TABLE IF NOT EXISTS incidencias (
  id            BIGSERIAL PRIMARY KEY,
  fingerprint   TEXT NOT NULL,
  alerta        TEXT NOT NULL,
  severidad     TEXT,
  servidor      TEXT,
  instancia     TEXT,
  entorno       TEXT,
  resumen       TEXT,
  descripcion   TEXT,
  inicio        TIMESTAMPTZ NOT NULL,
  fin           TIMESTAMPTZ,
  duracion_seg  INTEGER GENERATED ALWAYS AS (EXTRACT(EPOCH FROM (fin - inicio))::INTEGER) STORED,
  escalada      BOOLEAN DEFAULT FALSE,
  reparacion    TEXT,
  analisis_ia   TEXT,
  silenciada_por TEXT,
  creado        TIMESTAMPTZ DEFAULT now(),
  UNIQUE (fingerprint, inicio)
);
CREATE INDEX IF NOT EXISTS incidencias_inicio_idx ON incidencias (inicio DESC);

CREATE TABLE IF NOT EXISTS acciones (
  id        BIGSERIAL PRIMARY KEY,
  fecha     TIMESTAMPTZ DEFAULT now(),
  origen    TEXT,      -- auto | slack | comando
  usuario   TEXT,
  accion    TEXT,
  objetivo  TEXT,
  resultado TEXT,
  ok        BOOLEAN
);

-- Usuario de solo lectura para Grafana
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana') THEN
    CREATE ROLE grafana LOGIN PASSWORD 'grafana_lectura';
  END IF;
END $$;
GRANT SELECT ON incidencias, acciones TO grafana;
