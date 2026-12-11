param([string]$Ref = 'HEAD')

$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
Set-Location $root
$local = (New-Item -ItemType Directory -Force 'baseline/.phase4').FullName
$suffix = [guid]::NewGuid().ToString('N').Substring(0, 8)
$archive = Join-Path $local "source-$suffix.zip"
$context = Join-Path $local "source-$suffix"
git -c "safe.directory=$($root.Replace('\','/'))" archive --format=zip $Ref -o $archive
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Expand-Archive -LiteralPath $archive -DestinationPath $context
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase4:local $context
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$dockerfile = Get-Content (Join-Path $context 'Dockerfile') -Raw
($dockerfile.Substring(0,$dockerfile.IndexOf('FROM debian:')) + @'
RUN go version && go test ./middleware ./service ./controller ./relay ./relay/channel/openai
RUN go test -c ./model -o /agent-budget-model.test
FROM scratch
COPY --from=builder2 /agent-budget-model.test /
ENTRYPOINT ["/agent-budget-model.test"]
'@) | docker build -f - --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase4-model-test:local $context
exit $LASTEXITCODE
