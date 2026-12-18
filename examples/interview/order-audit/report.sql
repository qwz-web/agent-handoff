SELECT o.store,
       SUM(p.cents) AS paid,
       COALESCE(SUM(r.cents), 0) AS refunded,
       SUM(p.cents) - COALESCE(SUM(r.cents), 0) AS net
FROM orders AS o
JOIN payments AS p ON p.order_id = o.id AND p.state = 'ok'
LEFT JOIN refunds AS r ON r.order_id = o.id AND r.state = 'ok'
GROUP BY o.store
ORDER BY o.store;
