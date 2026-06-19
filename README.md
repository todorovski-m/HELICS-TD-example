# Transmission–Distribution Co-Simulation with PYPOWER, OpenDSS, and HELICS

This folder contains a standalone Python script (`cosimulation.py`) that runs a
24-hour power systems co-simulation coupling a **transmission network** (solved by
PYPOWER) with a **distribution network** (solved by OpenDSS) through the
**HELICS** co-simulation framework.

---

## Table of Contents

1. [Background: why co-simulate transmission and distribution?](#1-background)
2. [The two network models](#2-the-two-network-models)
3. [What HELICS does and why it is needed](#3-what-helics-does)
4. [Architecture of this simulation](#4-architecture)
5. [The coupling interface — what is exchanged](#5-the-coupling-interface)
6. [The iterative convergence algorithm](#6-iterative-convergence)
7. [The 24-hour load curve](#7-the-24-hour-load-curve)
8. [File structure](#8-file-structure)
9. [Prerequisites and installation](#9-prerequisites-and-installation)
10. [How to run](#10-how-to-run)
11. [Understanding the terminal output](#11-understanding-the-terminal-output)
12. [Understanding `results_24h.csv`](#12-understanding-results_24hcsv)
13. [How to customise the simulation](#13-how-to-customise)
14. [Known limitations](#14-known-limitations)
15. [References](#15-references)

---

## 1. Background

### The traditional separation between T and D

Electric power grids are usually studied at two distinct levels:

| Level | Name                 | Typical voltage | Typical tool               |
| ----- | -------------------- | --------------- | -------------------------- |
| High  | **Transmission** (T) | 115 kV – 765 kV | PYPOWER, PSS/E, PowerWorld |
| Low   | **Distribution** (D) | 4 kV – 35 kV    | OpenDSS, Synergi, CYME     |

Transmission engineers model the high-voltage backbone that moves bulk power
across regions. Distribution engineers model the lower-voltage feeders that
deliver power to homes and businesses. Historically, each level was analysed in
isolation using simplified assumptions about the other.

### Why the separation is no longer enough

Modern power systems break these assumptions:

- **Distributed energy resources (DERs)** — rooftop solar, battery storage,
  electric vehicles — are connected at the distribution level but their
  aggregate behaviour affects transmission voltages and flows.
- **Voltage regulation at the feeder head** depends on the transmission bus
  voltage, which in turn depends on how much load (and generation) is on that
  feeder.

A **Transmission–Distribution (T&D) co-simulation** solves both models
simultaneously, letting them exchange information at their shared boundary — the
substation that connects the high-voltage grid to the feeder.

---

## 2. The two network models

### 2a. PYPOWER — IEEE 9-bus transmission system

PYPOWER is a Python port of the classic MATPOWER power-flow solver. It
represents the transmission network as a set of buses (nodes) and branches
(lines and transformers), and solves the **AC power flow** equations to find
voltages and currents everywhere in the network.

This simulation uses the **IEEE 9-bus test case** (`data/case9/case9.py`), a
small but realistic benchmark that has:

```
      Generator buses
      1 (slack) ─── 4 ─── 5 (← feeder here) ─── 6 ─── 3
                    │                              │
                    9                              7
                    │                              │
                    8 ─────────────────────────── 2
```

- **3 generators** at buses 1, 2, 3 (bus 1 is the slack/reference)
- **3 loads** at buses 5, 7, 9
- Operating at **345 kV**

Bus 5 is chosen as the **point of common coupling (PCC)**: the location in the
transmission grid where the distribution feeder(s) are attached. Its original
load in the test case is 90 MW + 30 Mvar, which the co-simulation replaces with
the real-time demand reported by OpenDSS.

### 2b. OpenDSS — IEEE 13-node distribution feeder

OpenDSSdirect (`odd`) is a Python interface to OpenDSS, the industry-standard
open-source distribution power-flow engine developed by EPRI.

This simulation uses the **IEEE 13-node test feeder** (`data/IEEE13/`), a
well-known unbalanced three-phase distribution system that includes:

- A 115 kV / 4.16 kV substation transformer (the feeder head)
- Overhead and underground lines
- Spot and distributed loads
- Capacitor banks and a voltage regulator

The voltage source (`Vsource`) at the feeder head is driven by the voltage that
PYPOWER reports at bus 5. After solving the feeder, the total three-phase
active and reactive power drawn at the feeder head is reported back to PYPOWER.

**20 identical copies** of this feeder are aggregated at bus 5. Since all
copies are identical and see the same terminal voltage, their combined demand is
simply 20 × the single-feeder result. This scaling makes the distribution load
comparable in magnitude to the original 90 MW transmission load, which produces
a more physically meaningful voltage drop on the transmission network.

---

## 3. What HELICS does

### The problem HELICS solves

Both solvers (PYPOWER and OpenDSS) are separate programs with their own data
structures and execution loops. They need to:

1. **Run simultaneously** — each solver steps through time at the same rate.
2. **Exchange data** at every time step — PYPOWER sends a voltage to OpenDSS;
   OpenDSS sends a load back to PYPOWER.
3. **Synchronise** — neither solver should advance to the next time step until
   both have finished exchanging data for the current step.

HELICS (Hierarchical Engine for Large-scale Infrastructure Co-Simulation) is a
middleware layer that handles all of this. It acts like a switchboard operator
between the two programs.

### HELICS vocabulary

| Term             | What it means in this simulation                                          |
| ---------------- | ------------------------------------------------------------------------- |
| **Federate**     | One participating simulator — here either PYPOWER or OpenDSS              |
| **Broker**       | The central coordinator that routes messages between federates            |
| **Publication**  | A value that a federate announces to the world                            |
| **Subscription** | A value that a federate reads from another federate's publication         |
| **Time step**    | One agreed moment in simulated time at which all federates exchange data  |
| **Time grant**   | The broker's confirmation that a federate may proceed to a requested time |

### Communication transport

HELICS uses **ZeroMQ (ZMQ)** as its default message-passing layer. Each
federate connects to the broker over a local TCP socket (`localhost:23405`).
This is why the two federates must run as separate OS processes rather than
threads — ZMQ contexts are not safe to share across threads within the same
process. Python's `multiprocessing` module is used to give each federate its
own process and its own ZMQ context.

---

## 4. Architecture

```
 ┌─────────────────────────────────────────────────────────────────┐
 │  Main process                                                   │
 │                                                                 │
 │  ┌──────────────────┐          ┌──────────────────────────┐     │
 │  │   HELICS Broker  │          │   Python multiprocessing │     │
 │  │  (ZMQ, port      │          │                          │     │
 │  │   23405)         │          │  ┌────────────────────┐  │     │
 │  │                  │◄────────►│  │  PYPOWER process   │  │     │
 │  │  routes messages │          │  │  (transmission)    │  │     │
 │  │  between the two │          │  └────────────────────┘  │     │
 │  │  federates       │          │                          │     │
 │  │                  │◄────────►│  ┌────────────────────┐  │     │
 │  │                  │          │  │  OpenDSS process   │  │     │
 │  │                  │          │  │  (distribution)    │  │     │
 │  └──────────────────┘          │  └────────────────────┘  │     │
 │                                └──────────────────────────┘     │
 └─────────────────────────────────────────────────────────────────┘
```

The execution flow for the whole program:

```mermaid
flowchart TD
    A([python cosimulation.py]) --> B[main: create HELICS broker]
    B --> C[spawn PYPOWER process]
    B --> D[spawn OpenDSS process]
    C --> E[PYPOWER: HELICS setup\npublish 'voltage'\nsubscribe to 'load']
    D --> F[OpenDSS: load IEEE-13 DSS\nHELICS setup\nsubscribe to 'voltage'\npublish 'load']
    E --> G[Enter execution mode]
    F --> G
    G --> H[Hour loop h = 0 … 23]
    H --> I[Inner Gauss-Seidel loop]
    I --> J[PYPOWER: read load\nsolve power flow\npublish voltage]
    J --> K[OpenDSS: read voltage\nscale loads\nsolve feeder\npublish load]
    K --> L{converged?\nΔV < 1e-4 pu}
    L -- no --> I
    L -- yes --> M[record results for hour h]
    M --> N{h < 23?}
    N -- yes --> H
    N -- no --> O[write results_24h.csv]
    O --> P[disconnect federates]
    P --> Q([done])
```

---

## 5. The coupling interface

The two federates exchange exactly **two scalar complex numbers** per iteration:

### PYPOWER → OpenDSS: `voltage` (publication name)

PYPOWER publishes the bus-5 voltage as two separate scalar values:

- **Voltage magnitude** in per-unit (pu)
- **Voltage angle** in degrees

OpenDSS receives this and sets its `Vsource` (the voltage source at the feeder
head) accordingly:

- `BasekV = voltage_pu × BASEKV_nominal` (converts pu → kV)
- `AngleDeg = angle`

### OpenDSS → PYPOWER: `load` (publication name)

After solving the feeder, OpenDSS reads the three-phase active and reactive
power flowing into the feeder on line 650632 (the first line out of the
substation). It then publishes the **aggregated load of all 20 feeders**:

- **Real part** = total active power P in MW
- **Imaginary part** = total reactive power Q in Mvar

PYPOWER receives this and updates bus 5:

```python
case["bus"][4][3] = P_MW   # column 3 = Pd (active load demand)
case["bus"][4][4] = Q_Mvar # column 4 = Qd (reactive load demand)
```

It then re-runs the full 9-bus AC power flow with the new bus-5 load.

---

## 6. Iterative convergence

### Why a single exchange is not enough

At each hour, the transmission voltage at bus 5 depends on how much load the
distribution feeder draws. But how much the feeder draws depends on the voltage
at its source — which is bus 5. This circular dependency cannot be resolved in
a single pass.

The classic numerical method for breaking this loop is **Gauss-Seidel
iteration**: alternate between the two solvers, feeding each one the latest
output of the other, until the solution stops changing.

### How it works in this simulation

```
Iteration 0:
  PYPOWER  reads load  = 0 (default, nothing published yet for this hour)
  PYPOWER  solves      → V₀
  OpenDSS  reads V     = 0 (default) → uses nominal voltage
  OpenDSS  solves      → P₀, Q₀

Iteration 1:
  PYPOWER  reads load  = P₀, Q₀   (from OpenDSS iteration 0)
  PYPOWER  solves      → V₁
  OpenDSS  reads V     = V₀        (from PYPOWER iteration 0)
  OpenDSS  solves      → P₁, Q₁

Iteration k:
  ...
  converged when |V_k − V_{k−1}| < CONV_TOL (default 1e-4 pu)
```

In practice this system converges in **3–4 iterations per hour** because the
T&D coupling in this test case is relatively weak (the feeder load is small
compared to the total generation capacity).

### HELICS iterative time requests

Standard HELICS time requests (`helicsFederateRequestTime`) move all federates
to the next time step. To stay at the same time step for multiple iterations,
the simulation uses `helicsFederateRequestTimeIterative`, which accepts an
additional argument:

| Argument                                     | Meaning                                |
| -------------------------------------------- | -------------------------------------- |
| `helics_iteration_request_force_iteration`   | "I want to iterate again at this time" |
| `helics_iteration_request_no_iteration`      | "I am done — you may advance time"     |
| `helics_iteration_request_iterate_if_needed` | "Iterate if anyone else is iterating"  |

PYPOWER **drives** convergence: it uses `force_iteration` until `|ΔV| <
CONV_TOL`, then switches to `no_iteration`. The broker advances to the next
hour only when **all** federates agree they are done.

OpenDSS uses `iterate_if_needed`: it simply follows PYPOWER's lead. When
PYPOWER says it is done, HELICS tells both federates to advance and both break
out of the inner loop.

---

## 7. The 24-hour load curve

The simulation uses a typical composite (residential + commercial) load profile.
Each value is a **per-unit multiplier** applied to all loads in the OpenDSS
feeder model (`odd.Solution.LoadMult(factor)`).

```
Hour:    00  01  02  03  04  05  06  07  08  09  10  11
Factor: .60 .55 .52 .50 .52 .58 .65 .75 .85 .90 .92 .94

Hour:    12  13  14  15  16  17   18  19  20  21  22  23
Factor: .95 .94 .92 .90 .92 .95  1.0 .98 .95 .90 .82 .72
```

A multiplier of 1.00 means "full rated load"; 0.50 means "half load". Because
the loads in OpenDSS are voltage-dependent (as they are in real feeders), the
actual MW/Mvar drawn changes both with the multiplier **and** with the bus
voltage received from PYPOWER.

---

## 8. File structure

```
HELICS-TD-example
│   ├── cosimulation.py      ← the standalone script described in this README
│   └── results_24h.csv      ← written after each run (git-ignored)
│   └── example_output.csv   ← committed reference run (view without running)
│
└── data/
    ├── case9/
    │   └── case9.py         ← IEEE 9-bus transmission test case (PYPOWER format)
    └── IEEE13/
        ├── IEEE13Nodeckt.dss    ← main OpenDSS circuit file for IEEE 13-node feeder
        └── IEEELineCodes.dss    ← line impedance data referenced by the main file
```

---

## 9. Prerequisites and installation

### Required Python packages

| Package            | Purpose                                       |
| ------------------ | --------------------------------------------- |
| `helics`           | HELICS Python bindings and embedded broker    |
| `pypower`          | Transmission AC power flow solver             |
| `opendssdirect.py` | Python interface to the OpenDSS engine        |
| `numpy`            | Numerical arrays (used by PYPOWER internally) |

## Installation

1. (Optional) Create a virtual environment:

```bash
   python -m venv helics-td-example
   source helics-td-example/bin/activate  # Windows: helics-td-example\Scripts\activate
```

1. Install dependencies:

```bash
   pip install -r requirements.txt
```

### Verifying the installation

```bash
python -c "import helics as h; print('HELICS', h.__version__)"
python -c "from importlib.metadata import version; print('PYPOWER', version('pypower'))"
python -c "import opendssdirect; print('OpenDSS', opendssdirect.__version__)"
python -c "import numpy; print('NumPy', numpy.__version__)"
```

---

## 10. How to run

```bash
cd HELICS-TD-example
python cosimulation.py
```

The simulation completes in a few seconds. Results are written to
`results_24h.csv` in the same folder. A committed reference copy is available
as `example_output.csv` if you want to inspect the expected results without
running the simulation.

---

## 11. Understanding the terminal output

The output is interleaved from two concurrent processes. A typical block for
one hour looks like this (hour 18:00, the evening peak):

```
[PYPOWER] 18:00 iter=0  P= 67.041 MW  V=0.932990 pu  ΔV=nan
[OpenDSS] 18:00  load=1.00  V=0.9330 pu  P=3519.5 kW  Q=1749.5 kvar
[PYPOWER] 18:00 iter=1  P= 70.390 MW  V=0.928991 pu  ΔV=4.00e-03
[OpenDSS] 18:00  load=1.00  V=0.9290 pu  P=3501.8 kW  Q=1744.3 kvar
[PYPOWER] 18:00 iter=2  P= 70.391 MW  V=0.928990 pu  ΔV=1.20e-06
[OpenDSS] 18:00  load=1.00  V=0.9290 pu  P=3501.8 kW  Q=1744.3 kvar
[PYPOWER] 18:00 iter=3  P= 70.037 MW  V=0.929378 pu  ΔV=3.88e-04
[PYPOWER] 18:00  → converged in 4 iter(s)  V=0.9294 pu  θ=-6.5026°
```

### Column by column

**PYPOWER lines (inner loop):**

| Field                      | Meaning                                                                      |
| -------------------------- | ---------------------------------------------------------------------------- |
| `18:00`                    | Simulated hour (midnight = 00:00)                                            |
| `iter=0`                   | Gauss-Seidel iteration counter (0 = first)                                   |
| `P= 67.041 MW`             | Active load received from OpenDSS this iteration (total, 20 feeders)         |
| `V=0.932990 pu`            | Bus-5 voltage magnitude after solving the transmission power flow            |
| `ΔV=nan`                   | Change in voltage vs. previous iteration (NaN on first pass, no prior value) |
| `ΔV=4.00e-03`              | 0.004 pu change → still iterating                                            |
| `→ converged in 4 iter(s)` | Summary line printed when the tolerance is met                               |
| `θ=-6.5026°`               | Bus-5 voltage angle (degrees) relative to the reference bus                  |

**OpenDSS lines (inner loop):**

| Field           | Meaning                                                 |
| --------------- | ------------------------------------------------------- |
| `load=1.00`     | Hourly load multiplier applied to all feeder loads      |
| `V=0.9330 pu`   | Voltage received from PYPOWER this iteration            |
| `P=3519.5 kW`   | Active power drawn at the feeder head (single feeder)   |
| `Q=1749.5 kvar` | Reactive power drawn at the feeder head (single feeder) |

> **Note**: OpenDSS prints per-feeder values; PYPOWER prints the 20-feeder total.

### The "unknown route" warning at hour 23

```
commWarning||mainbroker::unknown route and no broker, dropping message ...
```

This is expected and harmless. At the very last iteration of hour 23, OpenDSS
disconnects just before it can receive PYPOWER's final voltage publication.
Both solvers have already recorded their results for hour 23, so no data is
lost.

---

## 12. Understanding `results_24h.csv`

The CSV written by the PYPOWER process contains one row per hour (hours 0–23):

| Column           | Unit    | Description                                            |
| ---------------- | ------- | ------------------------------------------------------ |
| `hour`           | —       | Hour of day (0 = midnight, 23 = 11 pm)                 |
| `load_factor`    | pu      | Hourly load multiplier from `LOAD_CURVE`               |
| `P_total_MW`     | MW      | Total active load at bus 5 (20 feeders × per-feeder P) |
| `Q_total_Mvar`   | Mvar    | Total reactive load at bus 5                           |
| `V_bus5_pu`      | pu      | Converged bus-5 voltage magnitude                      |
| `angle_bus5_deg` | degrees | Converged bus-5 voltage angle                          |
| `n_iter`         | —       | Number of Gauss-Seidel iterations needed to converge   |

### What to look for

- **Load follows the curve**: `P_total_MW` should peak around 18:00–19:00 and
  be lowest around 03:00–04:00.
- **Voltage sags under heavy load**: `V_bus5_pu` is lowest when P is highest.
  The voltage should stay above 0.90 pu (within the ±10 % allowable band).
- **Voltage-dependent load feedback**: because OpenDSS feeder loads are
  voltage-sensitive, `P_total_MW` does not simply track `load_factor × constant`.
  When bus-5 voltage drops, the feeder draws slightly less power than a fixed
  load would.
- **Fast convergence**: `n_iter` should be 3–4 for every hour, confirming that
  the T&D coupling is weak enough for rapid Gauss-Seidel convergence.

### Quick plot (Python)

```python
import pandas as pd
import matplotlib.pyplot as plt

df = pd.read_csv("results_24h.csv")   # or "example_output.csv" to plot the reference run

fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 6), sharex=True)
ax1.plot(df["hour"], df["P_total_MW"], marker="o", label="P (MW)")
ax1.plot(df["hour"], df["Q_total_Mvar"], marker="s", label="Q (Mvar)")
ax1.set_ylabel("Power (MW / Mvar)")
ax1.legend(); ax1.grid(True)

ax2.plot(df["hour"], df["V_bus5_pu"], marker="o", color="green")
ax2.axhline(0.95, color="red", linestyle="--", label="0.95 pu limit")
ax2.set_ylabel("Bus-5 voltage (pu)")
ax2.set_xlabel("Hour of day")
ax2.legend(); ax2.grid(True)

plt.tight_layout()
plt.savefig("results_24h.png", dpi=150)
plt.show()
```

---

## 13. How to customise

All key parameters are defined as constants at the top of `cosimulation.py` and
can be changed without touching the simulation logic.

### Change the number of feeders

```python
N_FEEDERS = 20    # increase to increase the load seen by the transmission network
```

More feeders → heavier bus-5 load → lower bus-5 voltage.

### Change the load curve

Replace `LOAD_CURVE` with any list of 24 per-unit values:

```python
LOAD_CURVE = [0.5] * 8 + [1.0] * 8 + [0.7] * 8   # flat blocks
```

### Change the convergence tolerance

```python
CONV_TOL = 1e-4   # tighter (e.g. 1e-6) = more iterations, more accurate
```

### Use a different transmission case

Replace `case9` with any PYPOWER-compatible case function and adjust the bus
index if the PCC is at a different bus:

```python
from pypower.case14 import case14   # 14-bus IEEE test case
case = case14()
# change index 4 (bus 5) to whichever bus is the PCC
case["bus"][8][3:5] = Pg, Qg   # example: bus 9 in case14
```

### Use a different distribution feeder

Point `dss_file` at any OpenDSS circuit file and update the line name used to
read the feeder-head power:

```python
dss_file = "/path/to/my/circuit.dss"
...
odd.Circuit.SetActiveElement("MyFeederHeadLine")
```

---

## 14. Known limitations

1. **One-step lag on hour 0**: iteration 0 of the first hour uses default values
   (P=Q=0, V=0→nominal) because neither federate has published yet. The inner
   convergence loop corrects this within the same hour, so the recorded results
   for hour 0 are still valid.

2. **Static loads**: the IEEE 13-node feeder uses constant-power loads.
   `LoadMult` scales them uniformly. A more realistic simulation would use
   individual load shapes per customer class.

3. **Single PCC**: only one distribution feeder is connected, at bus 5. A full
   T&D co-simulation would attach feeders at multiple transmission buses.

4. **No dynamics**: both solvers run steady-state power flows, not dynamic
   simulations. Each hour is an independent snapshot.

5. **`/dev/null` suppresses PYPOWER output**: `runpf(..., fname="/dev/null")`
   silences PYPOWER's printed convergence report. This path does not exist on
   Windows; replace it with `os.devnull` for cross-platform compatibility.

---

## 15. References

- **HELICS documentation**: <https://helics.readthedocs.io>
- **PYPOWER**: <https://github.com/rwl/PYPOWER>
- **OpenDSS / OpenDSSdirect.py**: <https://dss-extensions.org>
- **IEEE 9-bus test case**: Stagg & El-Abiad, _Computer Methods in Power System
  Analysis_, McGraw-Hill, 1968.
- **IEEE 13-node test feeder**: Kersting, W.H., "Radial distribution test
  feeders," _IEEE Trans. Power Systems_, 6(3), 1991.
