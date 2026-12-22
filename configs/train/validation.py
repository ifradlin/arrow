from cfgx import include

config = {
    "interval": 1000,
    "sanity_scenes": 2,
    "benchmarks": {"worldtrack": include("../eval/benchmarks/worldtrack.py")},
}
