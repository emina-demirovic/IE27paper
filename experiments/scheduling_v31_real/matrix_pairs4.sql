CREATE TABLE matrix_order(name TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE);
CREATE TABLE band_dispatch(seq INTEGER PRIMARY KEY, sample_ticks INTEGER NOT NULL UNIQUE, host_percent REAL NOT NULL);

-- v2_eligible enforces the matrix cap inside the assignment transaction.
-- A free matrix slot has priority even when the host is fully busy.
DROP VIEW v2_next;
CREATE VIEW matrix_cpu_ready AS
SELECT band_host() < 100 AND band_sample() >
       COALESCE((SELECT ticks FROM v2_events WHERE delta>0 ORDER BY seq DESC LIMIT 1), 0) AS ready;

CREATE VIEW matrix_candidates AS
SELECT e.Id, t.name, m.position, t.k, t.arrival FROM v2_eligible e JOIN v2_tasks t ON t.name=e.Name
LEFT JOIN matrix_order m ON m.name=t.name
CROSS JOIN v2_config cfg CROSS JOIN v2_load l
WHERE t.p <= cfg.budget-l.reserved AND
      (m.name IS NOT NULL OR (SELECT ready FROM matrix_cpu_ready));
CREATE VIEW v2_next AS
SELECT Id, name FROM matrix_candidates
ORDER BY (position IS NULL), position, k DESC, arrival
LIMIT 1;

CREATE TRIGGER matrix_fill_record AFTER INSERT ON v2_events
WHEN NEW.delta>0 AND NOT EXISTS(SELECT 1 FROM matrix_order WHERE name=NEW.task)
BEGIN
    INSERT INTO band_dispatch VALUES(NEW.seq, band_sample(), band_host());
END;
