# Lab: FIFO (01), policies 22, 33 and 34 on several computers

The coordinator runs FIFO, 22 and 33 itself (`src/Coordinator/Scheduling`). Policy 34 (planned
order) is planned by `lab_study.py` right before its batch, with `--plan-seconds` (default 10) of
local search in the fluid simulator, and submitted as FIFO in the planned order. One computer runs the
coordinator and `lab_study.py`; every other computer runs one worker per physical core.

## Once per computer

```
git fetch && git switch scheduling_4.0 && git pull
```

- .NET 10 SDK (`dotnet --version`).
- Workers: Python with `numpy scikit-learn gymnasium` (`py -m pip install numpy scikit-learn gymnasium`).
- Coordinator computer: Python 3 (standard library only; `scipy` adds the lower-bound columns).

## 1. Coordinator (one computer)

Windows: `powershell -ExecutionPolicy Bypass -File scripts\lab\start-coordinator.ps1`
macOS: `bash scripts/lab/start-coordinator.sh`

It listens on `http://0.0.0.0:5031`, prints this computer's addresses, opens the Windows firewall
port when allowed and uses a fresh database in `lab-data/`.

## 2. Workers (every other computer)

Windows: `powershell -ExecutionPolicy Bypass -File scripts\lab\start-workers.ps1 -Coordinator http://IP:5031`
macOS: `bash scripts/lab/start-workers.sh http://IP:5031`

One worker per physical core, HostId = computer name, one BLAS thread per task. Keep the window open.

## 3. Measure (coordinator computer)

```
cd experiments/scheduling_v31_real
py lab_study.py hosts --url http://IP:5031          # every computer with its worker count
py lab_study.py smoke --url http://IP:5031          # 12 short tasks x 4 policies, ~1 min
py lab_study.py run   --url http://IP:5031 --policies 01-22 --sizes 192 --rounds 2 --name calibration
py lab_study.py fit   --study lab-results/calibration
py lab_study.py run   --url http://IP:5031 --policies 01-22-33-34 --sizes 192 --rounds 6 \
    --models lab-results/calibration/fitted-models.json --name main-192
```

`fit` also retrains K: one factor per task configuration (K_model = K x factor), fitted together
with the curves; 33 and 34 then use the corrected K (`--no-k-factors` keeps the template K).

Task sets (`--mix`, same total work as A at the same size, so B and C have more, shorter tasks):
A = template proportions (default), B = without the two largest matrix configurations,
C = half the matrix tasks. The calibration with A is valid for B and C.

```
py lab_study.py run --url http://IP:5031 --policies 01-22-33-34 --sizes 192 --rounds 6 --mix B \
    --models lab-results/calibration/fitted-models.json --name main-192-B
```

Pick `--sizes` around 48 x number of computers or more: with fewer tasks the longest matrix
alone decides the makespan. A run that stops can be resumed with the same command and `--name`.
Results: `lab-results/NAME/{runs,pairs,summary}.csv` and one JSON per run.

`py lab_study.py abort --url ...` cancels a stuck batch.
