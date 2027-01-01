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
   DATABASE_POOLING
{% if profile != 'minimal' %}
.. toctree::
   :maxdepth: 2

   TENANT_ISOLATION
{% endif %}
.. toctree::
   :maxdepth: 2
   :caption: Operations

   DEPLOYMENT
   PRODUCTION_CHECKLIST
   alerting_rules
   metrics
{% if profile != 'minimal' %}
.. toctree::
   :maxdepth: 2

   activity_logging
{% endif %}
.. toctree::
   :maxdepth: 2
   :caption: Features

   resilience_patterns
{% if profile != 'minimal' %}
.. toctree::
   :maxdepth: 2

   caching
{% endif %}{% if profile in ['external', 'ory'] %}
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
{% endif %}
.. toctree::
   :maxdepth: 2
   :caption: API Reference

   api

.. toctree::
   :maxdepth: 2
   :caption: Troubleshooting

   troubleshooting
{% if profile != 'minimal' %}
.. toctree::
   :maxdepth: 2

   testing_external_services
{% endif %}