"""Stable trial numbers; raw policy IDs and switches are used for replay and training."""
CATALOG = {
    ("MixRollout", None, False): "MixRollout (33)",
    ("BalancedMix", None, False): "BalancedMix (32)",
    ("MixThroughput", None, False): "MixThroughput (31)",
    ("FIFO", None, False): "FIFO (01)",
    ("LPT", None, False): "LPT (02)",
    ("LPT-KP", None, False): "LPT-KP (03)",
    ("V31", None, False): "V3.1 (04)",
    ("V31", 6, False): "V3.1-cap6 (05)",
    ("V31", 4, False): "V3.1-cap4 (06)",
    ("FamilyFIFO", None, False): "FamilyFIFO (07)",
    ("FamilyFIFOLastLong", None, False): "FamilyFIFOLastLong (08)",
    ("CpuBands", None, False): "CpuBands (09)",
    ("CpuBandsBlock10", None, False): "CpuBandsBlock10 (10)",
    ("CpuBandsBlock20Matrix", None, False): "CpuBandsBlock20Matrix (11)",
    ("CpuBandsBlock20Matrix", None, True): "CpuBandsBlock20Matrix-no-wait (12)",
    ("CpuBandsBlock20MatrixWait999", None, False): "CpuBandsBlock20MatrixWait999 (12b)",
    ("CpuBandsBlock30Matrix", None, False): "CpuBandsBlock30Matrix (13)",
    ("CpuBandsBlock60Matrix", None, False): "CpuBandsBlock60Matrix (14)",
    ("MatrixLookahead", None, False): "MatrixLookahead (15)",
    ("MatrixProgress", None, False): "MatrixProgress (16)",
    ("FIFOSoft7", None, False): "FIFOSoft7 (17)",
    ("MatrixPairs4", 4, False): "MatrixPairs4 (18)",
    ("MatrixBalance6", 6, False): "MatrixBalance6 (19)",
    ("MatrixElastic7", None, False): "MatrixElastic7 (20)",
    ("MatrixEarly8", None, False): "MatrixEarly8 (21)",
    ("MatrixGateForecast", None, False): "MatrixGateForecast (25)",
    ("MatrixCriticalFinish", None, False): "MatrixCriticalFinish (24)",
    ("MatrixAllGroups", None, False): "MatrixAllGroups (23b)",
    ("MatrixNextGroup", None, False): "MatrixNextGroup (23)",
    ("MatrixElasticCores", None, False): "MatrixElasticCores (22)",
}

MATRIX_SLOT_POLICIES = {"BalancedMix", "MatrixPairs4", "MatrixBalance6", "MatrixElastic7", "MatrixEarly8", "MatrixElasticCores", "MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast"}


def core_matrix_slots(workers):
    if workers > 10:
        other_slots = 2 + workers // 8
        return workers - other_slots
    return max(1, min(workers - 1, (7 * workers + 5) // 10))


def trial(policy, cap=None, no_wait=False):
    return CATALOG[policy, cap, no_wait], policy, cap, no_wait
