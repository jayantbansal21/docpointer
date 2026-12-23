-- A run that ended before the paid requests, for example a damaged file, does not use the limits of a visitor.
ALTER TABLE runs ADD COLUMN job_id uuid;
ALTER TABLE runs ADD COLUMN paid boolean NOT NULL DEFAULT true;
CREATE INDEX runs_job ON runs (job_id);
