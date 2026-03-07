"""
This file is used to define fixtures and configuration for pytest.
"""

def pytest_addoption(parser):
    """Add command line options to pytest."""
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="Run live integration tests against the real ERPNext server",
    )
