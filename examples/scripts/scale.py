"""Scale integer samples on stdin by a reviewed integer factor."""
import sys

factor = int(sys.argv[1])
for line in sys.stdin:
    if line.strip():
        print(int(line) * factor)
