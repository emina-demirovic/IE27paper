-- K is rounded to milliseconds for deterministic comparisons at equal loads.
CREATE TABLE matrix_target AS
SELECT COUNT(*) AS n, TOTAL(ROUND(t.k)) AS total_k
FROM matrix_order m JOIN v2_tasks t ON m.name=t.name;

-- Only MatrixEarly8 populates this table. Rank zero is the longest matrix.
CREATE TABLE matrix_leaders(name TEXT PRIMARY KEY, rank INTEGER NOT NULL UNIQUE);

DROP VIEW v2_next;
CREATE VIEW matrix_balanced_next AS
WITH running AS (
    SELECT COUNT(*) AS occupied, TOTAL(ROUND(t.k)) AS active_k
    FROM Experiments e JOIN v2_tasks t ON t.name=e.Name
    WHERE e.Status=1 AND e.Algorithm='numeric-matmul'
)
SELECT c.Id, c.name
FROM matrix_candidates c LEFT JOIN matrix_leaders leader ON leader.name=c.name
CROSS JOIN running r CROSS JOIN matrix_target g CROSS JOIN matrix_settings s
WHERE r.occupied < s.base_slots OR (SELECT ready FROM matrix_cpu_ready)
ORDER BY CASE WHEN r.occupied < s.base_slots THEN c.position IS NULL ELSE c.position IS NOT NULL END,
         CASE WHEN leader.rank IS NULL THEN 0
              WHEN (SELECT COUNT(*) FROM v2_events e JOIN matrix_order m ON m.name=e.task
                    WHERE e.delta>0) % 4 = 0 THEN -1 ELSE 1 END,
         leader.rank, c.position / s.base_slots,
         CASE WHEN c.position IS NOT NULL THEN
             ABS((r.active_k + MAX(1,s.base_slots-r.occupied)*ROUND(c.k))*g.n
                 - MAX(s.base_slots,r.occupied+1)*g.total_k)
         END,
         c.k DESC, c.arrival
LIMIT 1;

CREATE VIEW v2_next AS SELECT * FROM matrix_balanced_next;

-- The reservation already includes the new task here. Only a matrix above
-- the base uses a CPU sample; ordinary non-matrix starts have their own trigger.
CREATE TRIGGER matrix_extra_record AFTER INSERT ON v2_events
WHEN NEW.delta>0 AND EXISTS(SELECT 1 FROM matrix_order WHERE name=NEW.task)
     AND (SELECT COUNT(*) FROM Experiments WHERE Status=1 AND Algorithm='numeric-matmul')
         > (SELECT base_slots FROM matrix_settings)
BEGIN
    INSERT INTO band_dispatch VALUES(NEW.seq, band_sample(), band_host());
END;
