FastAPI Template
================

This documentation is designed for future developers (including AI agents)
using the template as the foundation for new services.

.. toctree::
   :maxdepth: 2
   :caption: Getting Started

   ../QUICKSTART
   ../CONFIGURATION-GUIDE

.. toctree::
   :maxdepth: 2
   :caption: Architecture

   conventions
   architecture
   howto_add_feature
   decision_log

.. toctree::
   :maxdepth: 2
   :caption: Configuration

   configuration
.. COPIER:PROFILE-DEMO-BEGIN
   TENANT_ISOLATION
.. COPIER:PROFILE-DEMO-END
   DATABASE_POOLING

.. toctree::
   :maxdepth: 2
   :caption: Operations

   DEPLOYMENT
   PRODUCTION_CHECKLIST
   alerting_rules
   metrics
.. COPIER:PROFILE-DEMO-BEGIN
   activity_logging
.. COPIER:PROFILE-DEMO-END

.. toctree::
   :maxdepth: 2
   :caption: Features

.. COPIER:PROFILE-INTEGRATION-BEGIN
   background_jobs
.. COPIER:PROFILE-INTEGRATION-END
.. COPIER:PROFILE-DEMO-BEGIN
   caching
.. COPIER:PROFILE-DEMO-END
   resilience_patterns
   service_integration_patterns

.. COPIER:PROFILE-INTEGRATION-BEGIN
.. toctree::
   :maxdepth: 2
   :caption: Implementation Guides

   implementing_email_service
   implementing_log_archival
   implementing_reports

.. COPIER:PROFILE-INTEGRATION-END
.. toctree::
   :maxdepth: 2
   :caption: API Reference

   api

.. toctree::
   :maxdepth: 2
   :caption: Troubleshooting

   troubleshooting
.. COPIER:PROFILE-DEMO-BEGIN
   testing_external_services
.. COPIER:PROFILE-DEMO-END
