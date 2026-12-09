-- DemoShop: a small online shop. Built by scripts/seed_demo.py (verdict/demo_shop.py).
-- Dates are ISO text (YYYY-MM-DD). Money is in euros, rounded to cents.
-- orders.total is the sum of the order's items (quantity * unit_price), before
-- discount and without freight. Revenue is total - discount (see contracts.yaml).

CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    phone       TEXT NOT NULL,
    city        TEXT NOT NULL,
    segment     TEXT NOT NULL,            -- consumer | small_business | corporate
    signup_date TEXT NOT NULL
);

CREATE TABLE products (
    product_id INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    category   TEXT NOT NULL,
    price      REAL NOT NULL
);

CREATE TABLE orders (
    order_id    INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
    order_date  TEXT NOT NULL,
    status      TEXT NOT NULL,            -- paid | cancelled | refunded | pending
    total       REAL NOT NULL,
    discount    REAL NOT NULL,
    freight     REAL NOT NULL
);

CREATE TABLE order_items (
    order_id   INTEGER NOT NULL REFERENCES orders(order_id),
    product_id INTEGER NOT NULL REFERENCES products(product_id),
    quantity   INTEGER NOT NULL,
    unit_price REAL NOT NULL,
    PRIMARY KEY (order_id, product_id)   -- a product appears at most once per order
);

CREATE TABLE refunds (
    refund_id   INTEGER PRIMARY KEY,
    order_id    INTEGER NOT NULL REFERENCES orders(order_id),
    amount      REAL NOT NULL,
    refund_date TEXT NOT NULL
);

CREATE INDEX orders_customer ON orders(customer_id);
CREATE INDEX orders_date ON orders(order_date);
CREATE INDEX order_items_order ON order_items(order_id);
CREATE INDEX refunds_order ON refunds(order_id);
