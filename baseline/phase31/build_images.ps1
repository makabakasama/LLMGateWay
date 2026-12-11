param(
    [string]$SourceB = 'HEAD',
    [string]$DockerProxy
)

$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
Set-Location $root
New-Item -ItemType Directory -Force 'baseline/.phase31' | Out-Null
$env:PHASE31_BUILD_COMMIT = $SourceB
@'
import os,pathlib,subprocess,tarfile,tempfile
root=pathlib.Path.cwd()
for group,ref in [('a','b34ecdd25'),('b',os.environ['PHASE31_BUILD_COMMIT'])]:
    dst=pathlib.Path(tempfile.mkdtemp(prefix=f'source-{group}-',dir=root/'baseline/.phase31'))
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['git','-c',f'safe.directory={root.as_posix()}','archive',ref],stdout=archive,check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as source: source.extractall(dst,filter='data')
    (root/'baseline/.phase31'/f'build-path-{group}').write_text(str(dst),encoding='utf-8')
'@ | python -
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$args31 = @('--build-arg','GO_BUILDER_IMAGE=golang:1.25.1-alpine')
if ($DockerProxy) { $args31 += @('--build-arg',"HTTPS_PROXY=$DockerProxy",'--build-arg',"HTTP_PROXY=$DockerProxy") }
foreach ($group in 'a','b') {
    $ctx = Get-Content -LiteralPath "baseline/.phase31/build-path-$group"
    docker build @args31 -t "llmgateway-phase31:$group" $ctx
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
$src = Get-Content (Join-Path $ctx 'Dockerfile') -Raw
($src.Substring(0,$src.IndexOf('FROM debian:')) + @'
RUN go version && go test ./middleware ./service ./controller ./relay ./relay/channel/openai
RUN go test -c ./model -o /agent-budget-model.test
FROM scratch
COPY --from=builder2 /agent-budget-model.test /
ENTRYPOINT ["/agent-budget-model.test"]
'@) | docker build -f - @args31 -t llmgateway-phase31-model-test:local $ctx
exit $LASTEXITCODE
