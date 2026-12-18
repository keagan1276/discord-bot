# Build Soundy 2.0.0 from its tagged source so the Lavalink image always
# contains the exact plugin JAR required by the Soundy installation guide.
FROM gradle:9.4.1-jdk21-alpine AS soundy-build

RUN apk add --no-cache git
RUN git clone --depth 1 --branch v2.0.0 https://github.com/lpaiu-cs/soundy-plugin.git /tmp/soundy
WORKDIR /tmp/soundy
RUN ./gradlew --no-daemon :plugin:jar

FROM ghcr.io/lavalink-devs/lavalink:4-alpine
USER root
RUN mkdir -p /opt/Lavalink/plugins
COPY --from=soundy-build --chown=322:322 /tmp/soundy/plugin/build/libs/soundy-plugin-2.0.0.jar /opt/Lavalink/plugins/soundy-plugin-2.0.0.jar
USER lavalink
