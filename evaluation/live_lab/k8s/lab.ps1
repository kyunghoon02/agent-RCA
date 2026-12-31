param(
    [ValidateSet('setup', 'deploy', 'forward', 'delete')]
    [string]$Action = 'setup'
)

$ErrorActionPreference = 'Stop'
$labDir = Join-Path $env:TEMP 'rca-live-lab'
$cluster = 'rca-live-lab'
$context = "kind-$cluster"
$namespace = 'rca-live'
$kubeconfig = Join-Path $labDir 'kubeconfig'
$kind = Join-Path $labDir 'kind.exe'
$kubectl = Join-Path $labDir 'kubectl.exe'
$helm = Join-Path $labDir 'helm.exe'
$chart = Join-Path $labDir 'chaos-mesh.tgz'
$kubeArgs = @('--kubeconfig', $kubeconfig, '--context', $context, '--namespace', $namespace)

function Invoke-LabCommand {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program failed with exit code $LASTEXITCODE."
    }
}

function Get-VerifiedFile {
    param([string]$Uri, [string]$Path, [string]$Sha256)
    if ((Test-Path -LiteralPath $Path) -and (Get-FileHash -LiteralPath $Path).Hash -eq $Sha256) {
        return
    }
    $ProgressPreference = 'SilentlyContinue'
    $download = "$Path.download"
    Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile $download
    if ((Get-FileHash -LiteralPath $download).Hash -ne $Sha256) {
        throw "SHA-256 mismatch for $Uri."
    }
    Move-Item -Force -LiteralPath $download -Destination $Path
}

function Assert-LocalDocker {
    $dockerContext = Invoke-LabCommand docker @('context', 'show')
    $endpoint = Invoke-LabCommand docker @('context', 'inspect', $dockerContext, '--format', '{{.Endpoints.docker.Host}}')
    if ($endpoint -notlike 'npipe:*' -or ($env:DOCKER_HOST -and $env:DOCKER_HOST -notlike 'npipe:*')) {
        throw 'Use a local Windows Docker context with Linux containers.'
    }
    if ((Invoke-LabCommand docker @('info', '--format', '{{.OSType}}')) -ne 'linux') {
        throw 'Docker must be running Linux containers.'
    }
    if ($env:KIND_EXPERIMENTAL_PROVIDER -and $env:KIND_EXPERIMENTAL_PROVIDER -ne 'docker') {
        throw 'KIND_EXPERIMENTAL_PROVIDER must be unset or docker.'
    }
}

function Assert-LabCluster {
    $binding = Invoke-LabCommand docker @('port', "$cluster-control-plane", '6443/tcp')
    $node = Invoke-LabCommand docker @('inspect', "$cluster-control-plane") | Out-String | ConvertFrom-Json
    # config view reads the named file locally without contacting its server.
    $server = Invoke-LabCommand $kubectl ($kubeArgs + @('config', 'view', '--minify', '-o', 'jsonpath={.clusters[0].cluster.server}'))
    if ($binding -cnotmatch '^127\.0\.0\.1:\d+$' -or $node.Config.Labels.'io.x-k8s.kind.cluster' -ne $cluster -or $server -ne "https://$binding") {
        throw 'The kubeconfig does not point at the dedicated loopback kind API server.'
    }
    Invoke-LabCommand $kubectl ($kubeArgs + @('get', 'node', "$cluster-control-plane", '-o', 'name')) | Out-Null
}

Assert-LocalDocker

switch ($Action) {
    'setup' {
        New-Item -ItemType Directory -Force -Path $labDir | Out-Null
        Get-VerifiedFile 'https://github.com/kubernetes-sigs/kind/releases/download/v0.26.0/kind-windows-amd64' $kind '73FD914B9CD39DFB127FEB34333130B77837095719362122922D97A76E14DAF6'
        Get-VerifiedFile 'https://dl.k8s.io/release/v1.32.0/bin/windows/amd64/kubectl.exe' $kubectl '3601CB47C4D6A42B033A8F8FCA68BC6F24BAA99F5A1250FDB138D24A6C7CC749'
        $helmZip = Join-Path $labDir 'helm.zip'
        Get-VerifiedFile 'https://get.helm.sh/helm-v3.18.6-windows-amd64.zip' $helmZip '4263320A8D70DF0BB1E245534FBA1B541F9889005CDB68DEC9798B197C3F66B0'
        Expand-Archive -Force -LiteralPath $helmZip -DestinationPath $labDir
        Move-Item -Force -LiteralPath (Join-Path $labDir 'windows-amd64/helm.exe') -Destination $helm
        Get-VerifiedFile 'https://charts.chaos-mesh.org/chaos-mesh-2.8.10.tgz' $chart 'C0662F5BB277E6B77049486B500FD0EA5017637AF5641738FFC108B0C6972028'

        $clusters = Invoke-LabCommand $kind @('get', 'clusters')
        if ($clusters -notcontains $cluster) {
            Invoke-LabCommand $kind @('create', 'cluster', '--name', $cluster, '--kubeconfig', $kubeconfig, '--wait', '180s')
        }
        Assert-LabCluster
        Invoke-LabCommand $kubectl ($kubeArgs + @('apply', '-f', (Join-Path $PSScriptRoot 'namespace.yaml')))
        Invoke-LabCommand $helm @(
            'upgrade', '--install', 'chaos-mesh', $chart, '--kubeconfig', $kubeconfig, '--kube-context', $context,
            '--namespace', $namespace, '--set', 'clusterScoped=false', '--set', "controllerManager.targetNamespace=$namespace",
            '--set', 'controllerManager.leaderElection.enabled=false', '--set', 'dashboard.create=false',
            '--set', 'chaosDaemon.runtime=containerd', '--set', 'chaosDaemon.socketPath=/run/containerd/containerd.sock',
            '--set', 'images.registry=ghcr.io', '--wait', '--timeout', '240s'
        )
        Invoke-LabCommand $kubectl ($kubeArgs + @('wait', '--for=condition=Established', 'crd/networkchaos.chaos-mesh.org', '--timeout=60s'))
        Invoke-LabCommand $kubectl ($kubeArgs + @(
            'apply', '--dry-run=server', '-f', (Join-Path $PSScriptRoot 'profile-delay.yaml')
        ))
    }
    'deploy' {
        Assert-LabCluster
        $observability = Join-Path $PSScriptRoot '../observability'
        foreach ($service in @('prometheus', 'tempo', 'loki')) {
            $config = Join-Path $observability "$service.yaml"
            if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
                throw "Missing observability config: $config"
            }
        }
        Invoke-LabCommand $kind @('load', 'docker-image', 'agent-rca-live:local', '--name', $cluster)
        foreach ($service in @('prometheus', 'tempo', 'loki')) {
            $config = Join-Path $observability "$service.yaml"
            $manifest = Invoke-LabCommand $kubectl ($kubeArgs + @(
                'create', 'configmap', "$service-config", "--from-file=$service.yaml=$config", '--dry-run=client', '-o', 'yaml'
            ))
            $manifest | & $kubectl @kubeArgs apply -f -
            if ($LASTEXITCODE -ne 0) {
                throw "Could not apply $service-config."
            }
        }
        Invoke-LabCommand $kubectl ($kubeArgs + @('apply', '-f', (Join-Path $PSScriptRoot 'workloads.yaml')))
        # Restart pods to pick up a rebuilt local tag or updated ConfigMaps.
        $reload = @('gateway', 'orders', 'profile', 'prometheus', 'tempo', 'loki') | ForEach-Object { "deployment/$_" }
        Invoke-LabCommand $kubectl ($kubeArgs + @('rollout', 'restart') + $reload)
        foreach ($service in @('gateway', 'orders', 'profile', 'db', 'cache', 'prometheus', 'tempo', 'loki')) {
            Invoke-LabCommand $kubectl ($kubeArgs + @('rollout', 'status', "deployment/$service", '--timeout=180s'))
        }
    }
    'forward' {
        Assert-LabCluster
        $processes = @()
        $ports = [ordered]@{ gateway = '18100:8000'; db = '18132:5432'; prometheus = '18190:9090'; loki = '18110:3100'; tempo = '18120:3200' }
        try {
            foreach ($service in $ports.Keys) {
                $arguments = "--kubeconfig `"$kubeconfig`" --context $context --namespace $namespace port-forward --address 127.0.0.1 svc/$service $($ports[$service])"
                $processes += Start-Process -FilePath $kubectl -ArgumentList $arguments -PassThru -WindowStyle Hidden `
                    -RedirectStandardOutput (Join-Path $labDir "$service-forward.log") `
                    -RedirectStandardError (Join-Path $labDir "$service-forward.err.log")
            }
            Write-Host "Forwarding requested on 127.0.0.1. See *-forward.log in $labDir. Press Ctrl+C to stop."
            while ($true) {
                foreach ($process in $processes) {
                    if ($process.HasExited) {
                        throw "A port-forward exited with code $($process.ExitCode). See *-forward.err.log in $labDir."
                    }
                }
                Start-Sleep -Seconds 1
            }
        }
        finally {
            foreach ($process in $processes) {
                if (-not $process.HasExited) {
                    Stop-Process -InputObject $process
                }
            }
        }
    }
    'delete' {
        $clusters = Invoke-LabCommand $kind @('get', 'clusters')
        if ($clusters -contains $cluster) {
            Assert-LabCluster
            Invoke-LabCommand $kind @('delete', 'cluster', '--name', $cluster, '--kubeconfig', $kubeconfig)
        }
    }
}
