"""
24-hour T&D co-simulation: PyPower (transmission) + OpenDSS (distribution)
coupled via HELICS.

Topology
--------
  PyPower 9-bus system <---voltage---> 20 × OpenDSS IEEE-13 feeders @ bus 5
                       <---load------

Time axis
---------
  24 hourly steps driven by a typical composite load curve.  OpenDSS scales
  all feeder loads by the hourly per-unit factor before solving; PyPower sees
  the aggregated transmission-level demand and updates bus-5 voltage.

Outputs
-------
  results_24h.csv  —  hour, load_factor, P_total_MW, Q_total_Mvar,
                       V_bus5_pu, angle_bus5_deg

Usage
-----
    python cosimulation.py
"""

import os
import time
import multiprocessing as mp

# ---------------------------------------------------------------------------
# Simulation parameters
# ---------------------------------------------------------------------------
NUM_HOURS = 24  # simulate one full day
DELTAT = 3600.0  # one hour per HELICS time step (seconds)
N_FEEDERS = 20  # identical IEEE-13 feeders aggregated at bus 5
CONV_TOL = 1e-4  # convergence tolerance on bus-5 voltage magnitude (pu)
MAX_ITER = 50  # safety cap on inner iterations per hour

# Typical composite (residential + commercial) 24-hour load curve, per-unit.
# Index 0 = midnight, index 23 = 11 pm.
LOAD_CURVE = [
    0.60,
    0.55,
    0.52,
    0.50,
    0.52,
    0.58,
    0.65,
    0.75,
    0.85,
    0.90,
    0.92,
    0.94,
    0.95,
    0.94,
    0.92,
    0.90,
    0.92,
    0.95,
    1.00,
    0.98,
    0.95,
    0.90,
    0.82,
    0.72,
]

# The broker expects exactly 2 federates
BROKER_INIT = "-f 2 --name=mainbroker"
FED_INIT = "--broker=localhost --federates=1"


# ---------------------------------------------------------------------------
# PyPower federate  (transmission solver)
# ---------------------------------------------------------------------------
def run_pypower_federate():
    """Transmission federate: 9-bus PyPower power flow."""
    # Imports are inside the function so each spawned process loads its own
    # copies of the libraries (required on macOS where mp start method is 'spawn').
    import sys
    import pypower.ppoption
    from pypower.runpf import runpf
    import helics as h

    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(_here, "data", "case9"))
    from case9 import case9

    case = case9()
    ppopt = pypower.ppoption.ppoption(VERBOSE=0)

    # --- HELICS setup ---
    fedinfo = h.helicsCreateFederateInfo()
    h.helicsFederateInfoSetCoreName(fedinfo, "PyPowerFederate")
    h.helicsFederateInfoSetCoreTypeFromString(fedinfo, "zmq")
    h.helicsFederateInfoSetCoreInitString(fedinfo, FED_INIT)
    h.helicsFederateInfoSetTimeProperty(fedinfo, h.helics_property_time_delta, DELTAT)

    vfed = h.helicsCreateValueFederate("PyPowerFederate", fedinfo)

    # Publish bus-5 voltage (magnitude, angle) and subscribe to feeder load
    pub = h.helicsFederateRegisterGlobalTypePublication(vfed, "voltage", "complex", "")
    sub = h.helicsFederateRegisterSubscription(vfed, "load", "")
    sub.set_default(0.0)

    h.helicsFederateEnterExecutingMode(vfed)
    print("[PYPOWER] Entering execution mode")

    results = []  # collected each hour; written to CSV at the end

    # --- Outer time loop (one step per hour) ---
    granted_time = -1
    for hour in range(NUM_HOURS):
        request_time = (hour + 1) * DELTAT  # 3600, 7200, ..., 86400
        load_factor = LOAD_CURVE[hour]

        V_prev = None
        converged = False

        # --- Inner Gauss-Seidel loop ---
        # PyPower drives convergence: it requests force_iteration until
        # |V_new - V_prev| < CONV_TOL, then switches to no_iteration to
        # signal the broker that this time step is done.
        for k in range(MAX_ITER + 1):
            iter_req = (
                h.helics_iteration_request_no_iteration
                if converged
                else h.helics_iteration_request_force_iteration
            )
            granted_time, iter_state = h.helicsFederateRequestTimeIterative(
                vfed, request_time, iter_req
            )

            # Receive aggregated feeder load from the distribution federate
            complex_power = h.helicsInputGetComplex(sub)
            Pg, Qg = complex_power.real, complex_power.imag

            # Update bus-5 load and solve transmission power flow
            case["bus"][4][3:5] = Pg, Qg
            result, _ = runpf(case, fname="/dev/null", ppopt=ppopt)
            voltage, angle = result["bus"][4][7:9]

            dV = abs(voltage - V_prev) if V_prev is not None else float("nan")
            print(
                f"[PYPOWER] {hour:02d}:00 iter={k}  "
                f"P={Pg:7.3f} MW  V={voltage:.6f} pu  ΔV={dV:.2e}"
            )

            if V_prev is not None and dV < CONV_TOL:
                converged = True
            V_prev = voltage

            # Publish bus-5 voltage back to distribution federate
            h.helicsPublicationPublishComplex(pub, voltage, angle)

            if iter_state == h.helics_iteration_result_next_step:
                break

        print(
            f"[PYPOWER] {hour:02d}:00  → converged in {k + 1} iter(s)  "
            f"V={voltage:.4f} pu  θ={angle:.4f}°"
        )
        results.append(
            (
                hour,
                load_factor,
                round(Pg, 4),
                round(Qg, 4),
                round(voltage, 6),
                round(angle, 6),
                k + 1,
            )
        )

    # --- Save results ---
    import csv

    _here = os.path.dirname(os.path.abspath(__file__))
    csv_path = os.path.join(_here, "results_24h.csv")
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "hour",
                "load_factor",
                "P_total_MW",
                "Q_total_Mvar",
                "V_bus5_pu",
                "angle_bus5_deg",
                "n_iter",
            ]
        )
        w.writerows(results)
    print(f"[PYPOWER] Results saved to {csv_path}")

    # --- Teardown ---
    h.helicsFederateDisconnect(vfed)
    h.helicsFederateFree(vfed)
    print("[PYPOWER] Federate disconnected")


# ---------------------------------------------------------------------------
# OpenDSS federate  (distribution solver)
# ---------------------------------------------------------------------------
def run_opendss_federate():
    """Distribution federate: IEEE-13 node feeder solved with OpenDSSDirect."""
    import helics as h
    import opendssdirect as odd

    _here = os.path.dirname(os.path.abspath(__file__))
    dss_file = os.path.join(_here, "data", "IEEE13", "IEEE13Nodeckt.dss")

    # Load and solve the base DSS model to retrieve the nominal source voltage.
    # The initial solve may emit a non-fatal matrix-inversion warning (error 325)
    # that newer opendssdirect raises as a Python exception; catch and ignore it.
    odd.Command(f"redirect {dss_file}")
    try:
        odd.Command("Solve")
    except Exception as e:
        print(f"[OpenDSS] Initial solve warning (ignored): {e}")

    odd.Circuit.SetActiveClass("Vsource")
    odd.Circuit.SetActiveElement("source")
    BASEKV = odd.Vsources.BasekV()  # nominal source voltage (kV)

    # --- HELICS setup ---
    fedinfo = h.helicsCreateFederateInfo()
    h.helicsFederateInfoSetCoreName(fedinfo, "OpenDSSFederate")
    h.helicsFederateInfoSetCoreTypeFromString(fedinfo, "zmq")
    h.helicsFederateInfoSetCoreInitString(fedinfo, FED_INIT)
    h.helicsFederateInfoSetTimeProperty(fedinfo, h.helics_property_time_delta, DELTAT)

    vfed = h.helicsCreateValueFederate("OpenDSSFederate", fedinfo)

    # Subscribe to transmission voltage, publish feeder-head load
    sub = h.helicsFederateRegisterSubscription(vfed, "voltage", "")
    sub.set_default(0.0)
    pub = h.helicsFederateRegisterGlobalTypePublication(vfed, "load", "complex", "")

    h.helicsFederateEnterExecutingMode(vfed)
    print("[OpenDSS] Entering execution mode")

    # --- Outer time loop (one step per hour) ---
    granted_time = -1
    for hour in range(NUM_HOURS):
        request_time = (hour + 1) * DELTAT  # 3600, 7200, ..., 86400
        load_factor = LOAD_CURVE[hour]

        # Apply load multiplier once per hour (same across all inner iterations)
        odd.Solution.LoadMult(load_factor)

        # --- Inner Gauss-Seidel loop ---
        # OpenDSS uses iterate_if_needed: it follows PyPower's convergence signal.
        while True:
            granted_time, iter_state = h.helicsFederateRequestTimeIterative(
                vfed, request_time, h.helics_iteration_request_iterate_if_needed
            )

            # Receive voltage from the transmission federate
            complex_voltage = h.helicsInputGetComplex(sub)
            voltage, angle = complex_voltage.real, complex_voltage.imag

            # Update Vsource and solve distribution power flow.
            # Guard against voltage=0 on the very first iteration of hour 0.
            odd.Circuit.SetActiveClass("Vsource")
            odd.Circuit.SetActiveElement("source")
            if voltage > 1e-6:
                odd.Vsources.AngleDeg(angle)
                odd.Vsources.BasekV(voltage * BASEKV)
            odd.Command("Solve")

            # Read feeder-head power on line 650632 (terminal 1, phases A/B/C)
            # Powers() returns interleaved [P1, Q1, P2, Q2, P3, Q3, ...] in kW/kvar
            odd.Circuit.SetActiveClass("Line")
            odd.Circuit.SetActiveElement("650632")
            powers = odd.CktElement.Powers()
            S = sum(complex(powers[i], powers[i + 1]) for i in range(0, 6, 2))
            Pg, Qg = S.real, S.imag
            print(
                f"[OpenDSS] {hour:02d}:00  load={load_factor:.2f}  "
                f"V={voltage:.4f} pu  P={Pg:.1f} kW  Q={Qg:.1f} kvar"
            )

            # Publish aggregated load in MW/Mvar: scale by number of feeders
            h.helicsPublicationPublishComplex(
                pub, N_FEEDERS * Pg / 1000.0, N_FEEDERS * Qg / 1000.0
            )

            if iter_state == h.helics_iteration_result_next_step:
                break

    # --- Teardown ---
    h.helicsFederateDisconnect(vfed)
    h.helicsFederateFree(vfed)
    print("[OpenDSS] Federate disconnected")


def main():
    import helics as h

    print(f"HELICS version: {h.helicsGetVersion()}")

    # Create broker before starting any federates
    broker = h.helicsCreateBroker("zmq", "", BROKER_INIT)
    if h.helicsBrokerIsConnected(broker):
        print("Broker created and connected")

    # Run both federates as separate processes so each gets its own
    # ZMQ context (required by HELICS; also matches the original two-kernel
    # notebook design).
    p_pypower = mp.Process(target=run_pypower_federate, name="PyPower")
    p_opendss = mp.Process(target=run_opendss_federate, name="OpenDSS")

    p_pypower.start()
    p_opendss.start()

    p_pypower.join()
    p_opendss.join()

    # Wait for broker to finish before closing the library
    while h.helicsBrokerIsConnected(broker):
        time.sleep(0.5)

    h.helicsCloseLibrary()
    print("Broker disconnected — co-simulation complete")


if __name__ == "__main__":
    # 'spawn' is the default on macOS (Python 3.8+). Setting it explicitly
    # here ensures consistent behaviour across platforms.
    mp.set_start_method("spawn")
    main()
