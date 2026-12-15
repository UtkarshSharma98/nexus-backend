"""Preserved legacy RPG domain mappings and deep-copy helpers."""

import copy

STREAM_CLASS_MAPPING = {
    "10th Standard (Boards Prep)": "Initiate Operator",
    "12th Standard (Science/Commerce/Arts)": "Foundation Cadet",
    "B.Tech (Bachelor of Technology)": "Cybernetic Architect",
    "M.Tech (Master of Technology)": "Quantum Architect",
    "MBBS (Bachelor of Medicine, Bachelor of Surgery)": "Bio-Patch Medic",
    "MD / MS (Doctor of Medicine / Master of Surgery)": "Chief Neuro-Surgeon",
    "B.Pharm (Bachelor of Pharmacy)": "Nano-Geneticist",
    "M.Pharm (Master of Pharmacy)": "Alchemical Bio-Engineer",
    "BCA (Bachelor of Computer Applications)": "Data Grid Tech",
    "MCA (Master of Computer Applications)": "Network Overlord",
    "BBA (Bachelor of Business Administration)": "Corpo-Executive",
    "MBA / PGDM (Master of Business Administration)": "Megacorp Strategist",
    "UPSC / Civil Services": "Network Grid Prefect",
    "REET / TET (Teaching Eligibility)": "Matrix Protocol Mentor",
    "NEET (Medical Entrance)": "Bio-Labs Intern",
    "JEE (Engineering Entrance)": "Mechanized Cadet",
}

CLASS_ENEMY_MATRIX = {
    "Initiate Operator": ["Homework Overload Drone", "Pop Quiz Sentinel", "Procrastination Phantom"],
    "Foundation Cadet": ["Algebraic Matrix Golem", "Grammar Error Glitch", "Syllabus Behemoth"],
    "Cybernetic Architect": ["Legacy Loop Bug", "Memory Leak Phantom", "Null Pointer Spectre", "Merge Conflict Titan"],
    "Quantum Architect": ["Distributed System Chaos", "Concurrency Deadlock", "Asymptotic Complexity Demon"],
    "Bio-Patch Medic": ["Pathogen Logic Bomb", "Anatomy Memory Wipe", "Clinical Trial Aberration"],
    "Chief Neuro-Surgeon": ["Malpractice Mirage", "Systemic Synapse Collapse", "Bio-Metric Override Overlord"],
    "Nano-Geneticist": ["Mutated Sequence Glitch", "Enzyme Inhibitor Spectre", "Chemical Spill Hazard"],
    "Alchemical Bio-Engineer": ["Formulation Volatility Void", "Batch Contamination Beast"],
    "Data Grid Tech": ["Uncompiled Stack Overflow", "Spaghetti Code Hydra", "Database Dropout"],
    "Network Overlord": ["Distributed DoS Swarm", "Packet Loss Wraith", "Root Cert Expiry Dragon"],
    "Corpo-Executive": ["Quarterly Review Reaper", "Micro-Management Drone", "Spreadsheet Vortex"],
    "Megacorp Strategist": ["Corpo Budget Auditor", "Market Deflation Specter", "Liquidity Crunch Titan"],
    "Network Grid Prefect": ["Bureaucracy Red-Tape Hydra", "Public Policy Paradox", "Civics Evaluation Sentinel"],
    "Matrix Protocol Mentor": ["Lesson Plan Disruption", "Evaluation Metric Anomalies", "Curriculum Shift Spec"],
}

STREAM_SKILL_TREES = {
    "10th Standard (Boards Prep)": {
        "sector_name": "The Alpha Outpost",
        "nodes": {
            "node_1": {"title": "Quadratic Equation Arrays", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 400, "required_mission": None},
            "node_2": {"title": "Chemical Redox Systems", "type": "Core Stance", "unlocked": False, "completed": False, "xp_reward": 500, "required_mission": "clear_algebra_basics"},
            "node_3": {"title": "Grammar Syntactic Matrices", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 600, "required_mission": "neutralize_redox_glitch"},
            "node_4": {"title": "Trigonometric Geometry Nodes", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 800, "required_mission": "decode_syntax_cipher"},
        },
    },
    "12th Standard (Science/Commerce/Arts)": {
        "sector_name": "Foundation Grid Nexus",
        "nodes": {
            "node_1": {"title": "Calculus Vector Streams", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 500, "required_mission": None},
            "node_2": {"title": "Macroeconomic Flow Control", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 600, "required_mission": "solve_limits_paradox"},
            "node_3": {"title": "Organic Synthesis Protocols", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 700, "required_mission": "balance_fiscal_leak"},
            "node_4": {"title": "Quantum Wave Foundations", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 900, "required_mission": "synthesize_carbon_core"},
        },
    },
    "B.Tech (Bachelor of Technology)": {
        "sector_name": "Silicon Foundry Matrix",
        "nodes": {
            "node_1": {"title": "Asymptotic Analysis Stance", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 600, "required_mission": None},
            "node_2": {"title": "Distributed Database Clusters", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 800, "required_mission": "optimize_runtime_complexity"},
            "node_3": {"title": "Network Socket Protocols", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1000, "required_mission": "resolve_shard_deadlock"},
            "node_4": {"title": "Automated Deployment Daemons", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1200, "required_mission": "handshake_secure_sockets"},
        },
    },
    "M.Tech (Master of Technology)": {
        "sector_name": "Quantum Singularity Lab",
        "nodes": {
            "node_1": {"title": "Neural Topology Optimization", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 800, "required_mission": None},
            "node_2": {"title": "Distributed Cryptography Chains", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 1000, "required_mission": "converge_weights_gradient"},
            "node_3": {"title": "Advanced Quantum Architecture", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1200, "required_mission": "breach_hash_chain"},
            "node_4": {"title": "Fault-Tolerant Compute Swarms", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1500, "required_mission": "entangle_qubit_registers"},
        },
    },
    "MBBS (Bachelor of Medicine, Bachelor of Surgery)": {
        "sector_name": "Bio-Patch Infirmary",
        "nodes": {
            "node_1": {"title": "Gross Anatomy Frameworks", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 600, "required_mission": None},
            "node_2": {"title": "Pathological Identification Stance", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 800, "required_mission": "map_skeletal_nexus"},
            "node_3": {"title": "Surgical Precision Vectors", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1000, "required_mission": "isolate_pathogen_strain"},
            "node_4": {"title": "Pharmacology Signal Injection", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1200, "required_mission": "execute_incisional_precision"},
        },
    },
    "MD / MS (Doctor of Medicine / Master of Surgery)": {
        "sector_name": "Sanctum Neuro-Surgical Core",
        "nodes": {
            "node_1": {"title": "Synaptic Re-Routing Stance", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 900, "required_mission": None},
            "node_2": {"title": "Microvascular Anastomosis", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 1100, "required_mission": "stabilize_cortex_synapse"},
            "node_3": {"title": "Internal Trauma Override", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1300, "required_mission": "suture_micro_vessel"},
            "node_4": {"title": "Nanobotic Bio-Sealing Arrays", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1600, "required_mission": "halt_arterial_hemorrhage"},
        },
    },
    "B.Pharm (Bachelor of Pharmacy)": {
        "sector_name": "Nano-Chemical Foundry",
        "nodes": {
            "node_1": {"title": "Medicinal Chemistry Blocks", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 550, "required_mission": None},
            "node_2": {"title": "Bio-Pharmaceutics Transport", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 750, "required_mission": "isolate_alkaloid_structure"},
            "node_3": {"title": "Toxicology Counter-Measures", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 950, "required_mission": "calculate_half_life_clearance"},
            "node_4": {"title": "Assay Analysis Protocols", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1150, "required_mission": "neutralize_cytotoxic_spill"},
        },
    },
    "M.Pharm (Master of Pharmacy)": {
        "sector_name": "Alchemical Production Spire",
        "nodes": {
            "node_1": {"title": "Targeted Molecular Delivery", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 750, "required_mission": None},
            "node_2": {"title": "Clinical Pharmacokinetics", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 950, "required_mission": "bind_liposome_receptor"},
            "node_3": {"title": "Industrial Formulation Synthesis", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1150, "required_mission": "model_plasma_concentration"},
            "node_4": {"title": "Polymer Matrix Coatings", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1400, "required_mission": "scale_fluidized_bed_batch"},
        },
    },
    "BCA (Bachelor of Computer Applications)": {
        "sector_name": "Data Grid Sector",
        "nodes": {
            "node_1": {"title": "Linear Data Structures", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 500, "required_mission": None},
            "node_2": {"title": "OOPs Polymorphism Gates", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 700, "required_mission": "traverse_linked_array"},
            "node_3": {"title": "OS Memory Allocation Pools", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 900, "required_mission": "override_virtual_inheritance"},
            "node_4": {"title": "Relational Query Normalization", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1100, "required_mission": "prevent_heap_overflow"},
        },
    },
    "MCA (Master of Computer Applications)": {
        "sector_name": "Network Overlord Core",
        "nodes": {
            "node_1": {"title": "Enterprise Design Clusters", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 700, "required_mission": None},
            "node_2": {"title": "Full-Stack System Routing", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 900, "required_mission": "refactor_singleton_faults"},
            "node_3": {"title": "Distributed Cloud Scalers", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1100, "required_mission": "configure_ingress_proxy"},
            "node_4": {"title": "Predictive AI Sub-Routines", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1350, "required_mission": "balance_load_spike"},
        },
    },
    "BBA (Bachelor of Business Administration)": {
        "sector_name": "Corpo-Executive District",
        "nodes": {
            "node_1": {"title": "Organizational Architecture", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 500, "required_mission": None},
            "node_2": {"title": "Financial Ledger Analysis", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 700, "required_mission": "streamline_hr_hierarchy"},
            "node_3": {"title": "Strategic Marketing Pipelines", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 900, "required_mission": "reconcile_balance_sheets"},
            "node_4": {"title": "Supply-Chain Grid Optimization", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1100, "required_mission": "launch_campaign_funnel"},
        },
    },
    "MBA / PGDM (Master of Business Administration)": {
        "sector_name": "Megacorp Strategy War-Room",
        "nodes": {
            "node_1": {"title": "Corporate Mergers Stance", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 800, "required_mission": None},
            "node_2": {"title": "Risk Mitigation Matrices", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 1000, "required_mission": "execute_hostile_takeover"},
            "node_3": {"title": "Venture Capital Valuation", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1200, "required_mission": "hedging_market_volatility"},
            "node_4": {"title": "Macro Global Expansion Maps", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1500, "required_mission": "audit_series_a_term_sheet"},
        },
    },
    "UPSC / Civil Services": {
        "sector_name": "Network Grid Bureaucracy",
        "nodes": {
            "node_1": {"title": "Constitutional Protocol Matrices", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 750, "required_mission": None},
            "node_2": {"title": "Macro-Geopolitical Alliances", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 950, "required_mission": "interpret_article_framework"},
            "node_3": {"title": "Public Policy Implementation", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 1150, "required_mission": "negotiate_bilateral_treaty"},
            "node_4": {"title": "Crisis Management Protocols", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1450, "required_mission": "distribute_rural_subsidies"},
        },
    },
    "REET / TET (Teaching Eligibility)": {
        "sector_name": "Matrix Protocol Academy",
        "nodes": {
            "node_1": {"title": "Pedagogical Schema Alignment", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 450, "required_mission": None},
            "node_2": {"title": "Child Cognition Blueprints", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 600, "required_mission": "apply_bloom_taxonomy"},
            "node_3": {"title": "Curriculum Design Engines", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 750, "required_mission": "analyze_piaget_stages"},
            "node_4": {"title": "Psychometric Testing Nodes", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 950, "required_mission": "format_formative_assessment"},
        },
    },
    "NEET (Medical Entrance)": {
        "sector_name": "Bio-Labs Sector",
        "nodes": {
            "node_1": {"title": "Human Anatomy Cells", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 500, "required_mission": None},
            "node_2": {"title": "Organic Reaction Mechanisms", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 750, "required_mission": "label_mitochondrial_matrix"},
            "node_3": {"title": "Plant Physiology Matrix", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 900, "required_mission": "solve_electrophilic_addition"},
            "node_4": {"title": "Genetics Sequence Parsing", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1100, "required_mission": "decode_calvin_cycle"},
        },
    },
    "JEE (Engineering Entrance)": {
        "sector_name": "Mechanized Cadence Crucible",
        "nodes": {
            "node_1": {"title": "Kinematic Calculus Arrays", "type": "Core Stance", "unlocked": True, "completed": False, "xp_reward": 550, "required_mission": None},
            "node_2": {"title": "Electromagnetic Flux Bounds", "type": "Pillar Stance", "unlocked": False, "completed": False, "xp_reward": 750, "required_mission": "resolve_projectile_vectors"},
            "node_3": {"title": "Aromatic Synthesis Gates", "type": "Thrust Stance", "unlocked": False, "completed": False, "xp_reward": 950, "required_mission": "integrate_gauss_surface"},
            "node_4": {"title": "Permutation Combinatorics", "type": "Transformation", "unlocked": False, "completed": False, "xp_reward": 1200, "required_mission": "isolate_benzene_derivative"},
        },
    },
}


def get_skill_tree_copy(stream_str: str) -> dict:
    """Return a deep copy of the skill tree for a stream so global state is never mutated."""
    lookup = stream_str if stream_str in STREAM_SKILL_TREES else "10th Standard (Boards Prep)"
    return copy.deepcopy(STREAM_SKILL_TREES[lookup])


def determine_rpg_class(stream_str: str) -> str:
    if stream_str in STREAM_CLASS_MAPPING:
        return STREAM_CLASS_MAPPING[stream_str]
    if "B.Tech" in stream_str or "M.Tech" in stream_str:
        return "Cybernetic Architect"
    if "MBBS" in stream_str or "Pharm" in stream_str or "MD" in stream_str:
        return "Bio-Patch Medic"
    if "MBA" in stream_str or "BBA" in stream_str:
        return "Megacorp Strategist"
    if "10th" in stream_str or "12th" in stream_str:
        return "Foundation Cadet"
    if "BCA" in stream_str or "MCA" in stream_str:
        return "Data Grid Tech"
    return "Freelance Operator"
