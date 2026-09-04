from django_hosts import patterns, host

host_patterns = patterns(
    '',
    host(r'www', 'main.urls', name='www'),
    host(r'support', 'support.urls', name='support'),
    host(r'master', 'master.urls', name='master'),
    host(r'payments', 'payments.urls', name='payments'),
    host(r'seller', 'seller.urls', name='seller'),
)
