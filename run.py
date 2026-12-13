"""Start the source checkout from any working directory."""
import sys
import os

# Isolated Python launches omit the script directory from sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.cli import main

if __name__ == "__main__":
    main()
