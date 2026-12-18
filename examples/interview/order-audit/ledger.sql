CREATE TABLE orders (id TEXT PRIMARY KEY, store TEXT NOT NULL);
CREATE TABLE payments (id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders, cents INTEGER NOT NULL, state TEXT NOT NULL);
CREATE TABLE refunds (id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders, cents INTEGER NOT NULL, state TEXT NOT NULL);

INSERT INTO orders VALUES
    ('A1', '北门店'), ('A2', '北门店'), ('B1', '南门店'), ('B2', '南门店'), ('B3', '南门店');
INSERT INTO payments VALUES
    ('P1', 'A1', 3000, 'ok'), ('P2', 'A1', 3000, 'ok'),
    ('P3', 'A2', 2500, 'ok'), ('P4', 'A2', 400, 'failed'),
    ('P5', 'B1', 4800, 'ok'), ('P6', 'B2', 1500, 'ok'), ('P7', 'B3', 900, 'failed');
INSERT INTO refunds VALUES
    ('R1', 'A1', 500, 'ok'), ('R2', 'A1', 500, 'ok'),
    ('R3', 'A2', 200, 'pending'), ('R4', 'B1', 1200, 'ok');
