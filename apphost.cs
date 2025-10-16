//#:package CommunityToolkit.Aspire.Hosting.NodeJS.Extensions@9.8.0
#:package Aspire.Hosting.Python@13.0.0-preview.1.25516.6
#:package Aspire.Hosting.PostgreSQL@13.0.0-preview.1.25516.6
#:package Aspire.Hosting.Redis@13.0.0-preview.1.25516.6
#:package Aspire.Hosting.Yarp@13.0.0-preview.1.25516.6
#:project ./Ping/Ping.csproj
#:sdk Aspire.AppHost.Sdk@13.0.0-preview.1.25516.6

using System.Security.Cryptography.X509Certificates;
using Projects;

var builder = DistributedApplication.CreateBuilder(args);

var bundle = builder.AddCertificateAuthorityCollection("system")
    .WithCertificatesFromStore(StoreName.Root, StoreLocation.LocalMachine, (cert) => cert.Subject != "CN=localhost")
    .WithCertificatesFromStore(StoreName.Root, StoreLocation.CurrentUser, (cert) => cert.Subject != "CN=localhost");

var pg = builder.AddPostgres("pg").AddDatabase("todos");
var cache = builder.AddRedis("cache");

var ping = builder.AddProject<Ping>("ping")
    .WithExternalHttpEndpoints();

#pragma warning disable ASPIREHOSTINGPYTHON001
var api = builder
    .AddPythonModule("api", "./api", "uvicorn")
    .WithUvEnvironment()
    .WithArgs("app:app", "--host", "{{- addressForServing \"api\" }}", "--port", "{{- portForServing \"api\" }}")
    .WithHttpEndpoint(port: 8000)
    .WithCertificateAuthorityCollection(bundle)
    .WithCustomCertificateAuthoritiesScope(CustomCertificateAuthoritiesScope.Override)
    .WithReference(pg)
    .WaitFor(pg)
    .WithReference(cache)
    .WaitFor(cache)
    .WithReference(ping)
    .WaitFor(ping)
    .WithExecutableCertificateTrustCallback(ctx =>
        {
            if (ctx.Scope == CustomCertificateAuthoritiesScope.Append)
            {
                // Python doesn't have a concept of appending to the default trust store so if we're going to
                // do any custom trust, we have to provide a default set ourself. It's not really feasible to
                // extract the
                foreach (var location in Enum.GetValues<StoreLocation>())
                {
                    using var rootStore = new X509Store(StoreName.Root, location);
                    rootStore.Open(OpenFlags.ReadOnly);
                    ctx.Certificates.AddRange(rootStore.Certificates);
                }
            }

            // See: https://docs.python-requests.org/en/latest/user/advanced/#ssl-cert-verification
            ctx.CertificateBundleEnvironment.Add("REQUESTS_CA_BUNDLE");

            // Override default opentelemetry-python certificate bundle path
            // See: https://opentelemetry-python.readthedocs.io/en/latest/exporter/otlp/otlp.html#module-opentelemetry.exporter.otlp
            ctx.CertificateBundleEnvironment.Add("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE");

            // Override default certificates path for Python modules that honor OpenSSL style paths
            ctx.CertificateBundleEnvironment.Add("SSL_CERT_FILE");

            return Task.CompletedTask;
        });
#pragma warning restore ASPIREHOSTINGPYTHON001

builder.AddYarp("web")
    .WithStaticFiles("./static")
    .WithConfiguration(c => c.AddRoute("/api/{**catch-all}", api));

builder.Build().Run();
