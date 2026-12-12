import itertools
from typing import Dict
from eeg.aliasing_sequence import paired_reversal_exhaustive_permutations
from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN

class GlobalSequenceAllocator:
    """
    Legacy runtime preview helper using a deterministic finite candidate search.

    The fixed 1,000-seed pool is not an unconditional mathematical guarantee and
    this legacy helper returns an empty mapping if its search is unsatisfied. The
    Foundation allocator in ``eeg.sequence_allocation`` provides atomic validation
    and structured failure. Runtime callers remain unchanged until Phase 7A1.
    """
    
    @classmethod
    def allocate_perfect_cycle_seeds(cls) -> Dict[int, str]:
        """
        Search the legacy pool for 12 seeds for the odd Runs in a 24-Run cycle.
        
        Returns:
            Dict[int, str]: A dictionary mapping the odd run number (1, 3, 5, ..., 23)
            to its globally optimal seed string.
        """
        pool = []
        # Versioned by the Foundation contract as the finite alloc_0..alloc_999 pool.
        for i in range(1000):
            seed = f"alloc_{i}"
            perms = paired_reversal_exhaustive_permutations(seed)
            pool.append({
                "seed": seed,
                "start": tuple(perms[0]),
                "end": tuple(perms[-2])
            })
            
        allocations = {}
        # We need 12 odd runs to cover 24 total runs
        needed_odd_runs = list(range(1, EXPERIMENT1_DESIGN.formal_run_count, 2))
        
        def solve(idx, used_starts, path):
            if idx >= len(needed_odd_runs):
                return path
            for seq in pool:
                if seq["start"] not in used_starts and seq["end"] not in used_starts and seq["start"] != seq["end"]:
                    new_used = set(used_starts)
                    new_used.add(seq["start"])
                    new_used.add(seq["end"])
                    res = solve(idx + 1, new_used, path + [seq["seed"]])
                    if res:
                        return res
            return None
            
        solution = solve(0, set(), [])
        if solution:
            for i, run_num in enumerate(needed_odd_runs):
                allocations[run_num] = solution[i]
        
        return allocations
