"""CloudWatch's ``put_metric_data`` for the application's own metrics, on PostgreSQL."""


class PgMetrics:
    def __init__(self, connect):
        self.connect = connect

    def put_metric_data(self, *, Namespace, MetricData):
        if Namespace != "Dapier/Triggers":
            raise ValueError("Unknown metric namespace")
        with self.connect() as connection:
            for metric in MetricData:
                connection.execute("SELECT dapier_v1.record_metric(%s,%s)", (metric["MetricName"], metric["Value"]))
