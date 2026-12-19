-- Append-only follow-up: bound unauthenticated state allocation across workers.
CREATE TABLE product.auth_rate_windows (
    bucket text NOT NULL,
    window_start timestamptz NOT NULL,
    attempts integer NOT NULL CHECK (attempts > 0),
    PRIMARY KEY (bucket, window_start)
);
