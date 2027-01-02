FastAPI Template
================

This documentation is designed for future developers (including AI agents)
using the template as the foundation for new services.

Start with the `Quickstart <../QUICKSTART.md>`_ and
`Configuration Guide <../CONFIGURATION-GUIDE.md>`_.

.. toctree::
   :maxdepth: 2
   :caption: Getting Started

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
   DATABASE_POOLING

.. COPIER:PROFILE-DEMO-BEGIN
.. toctree::
   :maxdepth: 2

   TENANT_ISOLATION
   deployment_variants

.. COPIER:PROFILE-DEMO-END
.. toctree::
   :maxdepth: 2
   :caption: Operations

   DEPLOYMENT
   PRODUCTION_CHECKLIST
   alerting_rules
   metrics

.. COPIER:PROFILE-DEMO-BEGIN
.. toctree::
   :maxdepth: 2

   activity_logging

.. COPIER:PROFILE-DEMO-END
.. toctree::
   :maxdepth: 2
   :caption: Features

   resilience_patterns

.. COPIER:PROFILE-SOURCE-BEGIN
.. toctree::
   :hidden:

   type-checker-comparison
.. COPIER:PROFILE-SOURCE-END

.. COPIER:PROFILE-DEMO-BEGIN
.. toctree::
   :maxdepth: 2

   caching

.. COPIER:PROFILE-DEMO-END
.. COPIER:PROFILE-INTEGRATION-BEGIN
.. toctree::
   :maxdepth: 2

   background_jobs
   service_integration_patterns

.. toctree::
   :maxdepth: 2
   :caption: Implementation Guides

   implementing_email_service
   implementing_log_archival
   implementing_reports
   copier_auth_configuration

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
.. toctree::
   :maxdepth: 2

   testing_external_services
.. COPIER:PROFILE-DEMO-END
